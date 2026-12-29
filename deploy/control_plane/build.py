"""部署镜像、BuildKit、实例卷布局与配置预检执行原语。"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_SECRET_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    DEPLOYMENT_CONTAINER_FILESYSTEM,
    DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL,
    DEPLOYMENT_IMAGE_BUILD_TIME_LABEL,
    DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL,
    DEPLOYMENT_IMAGE_ROLE_LABEL,
    DEPLOYMENT_IMAGE_SPECS,
    DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT,
    DeploymentImageSpec,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
    deployment_release_input_specs_by_digest_key,
)
from agent_contracts.deployment.repository_path import (
    is_canonical_deployment_repository_path,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
)
from deploy.buildkit_transport import (
    BuildkitNestedMtuRollbackError,
    ensure_project_builder_nested_mtu,
    verify_project_builder_nested_mtu,
)
from deploy.buildx_identity import (
    PROJECT_BUILDER_DOCKER_ENDPOINT,
    PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
    BuildkitRegistryConfig,
    BuildkitRegistryConfigError,
    BuildxBuilderIdentity,
    BuildxIdentityError,
    BuildxWorkerNetworkDriftError,
    buildx_version_matches,
    project_builder_registration_exists,
    project_builder_registry_config_matches,
    resolve_engine_buildkit_registry_config,
    resolve_project_builder_identity,
)
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    PLAN_SCHEMA,
    CommandExecutionPolicy,
    CommandRunner,
    DeploymentControlError,
    DeploymentPlanContext,
    plan_package_input,
)
from deploy.control_plane.diagnostics import (
    control_error,
    diagnostic_locations,
)
from deploy.control_plane.local_io import (
    SHA256_HEX_PATTERN,
    atomic_write,
    docker_image_tag_absent,
    ensure_private_directory_chain,
    sha256_bytes,
    single_inspect_document,
)
from deploy.control_plane.planning import (
    BUILDER_MAX_USED_SPACE,
    BUILDER_RESERVED_SPACE,
    DOCKER_IMAGE_ID_PATTERN,
    build_recipe_digest,
    clean_source_git_identity,
    host_file_contract_preflight,
    load_supply_chain_build_inputs,
    profile_contract,
)
from deploy.control_plane.storage import _ensure_application_postgres_initialized
from deploy.json_contract import canonical_json_bytes
from deploy.runtime_module_authorization import (
    authorized_python_module_args,
    validated_runtime_module_contract,
)
from deploy.temporary_container import (
    TemporaryContainerCleanupError,
    TemporaryContainerOwner,
    run_temporary_container,
)
from scripts.assets.dependency_inputs import (
    base_image_contexts,
    prepare_backend_dependency_context,
    source_dependency_context,
)
from scripts.assets.locked_inputs import AssetPreparationError, default_asset_root
from scripts.common.python_layout import repository_layout_declarations

_IMAGE_BUILD_HARD_TIMEOUT_SECONDS: Final[int] = 3600
_IMAGE_BUILD_INACTIVITY_TIMEOUT_SECONDS: Final[int] = 600
_IMAGE_BUILD_HEARTBEAT_SECONDS: Final[int] = 60
_RUNTIME_MODULE_SMOKE_TIMEOUT_SECONDS: Final[int] = 60


@dataclass(frozen=True, slots=True)
class RuntimeImageBuildResult:
    """保存一次真实角色镜像构建及运行验收的稳定身份。"""

    role: str
    image_reference: str
    image_id: str
    build_commit: str
    build_time: str
    recipe_digest: str
    runtime_user: str
    working_directory: str
    validation_command: tuple[str, ...]
    verified_modules: tuple[str, ...]


def _runtime_application_files(
    image_spec: DeploymentImageSpec,
) -> tuple[str, ...]:
    """按镜像验收命令与输入模板职责派生容器路径，不混入宿主实例材料位置。"""

    relative_paths: list[PurePosixPath] = []
    for argument in image_spec.runtime_validation_command or ():
        candidate = PurePosixPath(argument)
        if candidate.suffix != ".py":
            continue
        if argument.startswith("-") or not is_canonical_deployment_repository_path(candidate.as_posix()):
            raise ValueError("角色镜像验收命令包含非法 Python 应用路径")
        relative_paths.append(candidate)
    release_inputs = deployment_release_input_specs_by_digest_key()
    for digest_key in image_spec.runtime_application_input_digest_keys:
        relative_posix = PurePosixPath(release_inputs[digest_key].relative_path)
        if not is_canonical_deployment_repository_path(relative_posix.as_posix()):
            raise ValueError("角色镜像 release 输入路径非法")
        relative_paths.append(relative_posix)
    if len(relative_paths) != len(set(relative_paths)):
        raise ValueError("角色镜像应用侧文件职责重复")
    return tuple((CONTAINER_APPLICATION_ROOT / relative).as_posix() for relative in relative_paths)


def _authorized_runtime_module_args(
    release_root: Path,
    image_role: str,
    requested_module: str,
) -> tuple[str, str]:
    """在形成 Docker argv 前把模块请求闭合到同 release 的角色入口合同。"""

    try:
        return authorized_python_module_args(
            release_root,
            image_role,
            requested_module,
        )
    except (OSError, ValueError) as exc:
        raise control_error(
            "RUNTIME_MODULE_AUTHORIZATION_INVALID",
            image_role,
            "角色镜像执行入口与冻结 runtime module 合同不一致",
            "核对原 release 的角色入口合同及其授权模块",
        ) from exc


def _verify_runtime_module_imports(
    release_root: Path,
    *,
    image_role: str,
    image_reference: str,
    runner: CommandRunner,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> tuple[str, ...]:
    """在禁网只读根容器中验证并导入角色闭包，返回本次实际核验的模块。

    先复核镜像配置；宿主只读取冻结布局声明，源码闭包在镜像内核验，不要求离线包携带开发源码。
    未登记模块合同的角色返回空元组。"""

    image_spec = deployment_image_specs_by_role().get(image_role)
    if image_spec is None or image_spec.runtime_module_contract is None:
        return ()
    try:
        staging_modules = validated_runtime_module_contract(release_root, image_role).entry_modules
        runtime_user = image_spec.runtime_user
        expected_uid, expected_gid = (int(value) for value in runtime_user.split(":", 1))
        inspected = runner.run(("docker", "image", "inspect", image_reference))
        inspected_document = single_inspect_document(inspected.stdout)
        inspected_id = inspected_document.get("Id")
        config = inspected_document.get("Config")
        if (
            not isinstance(inspected_id, str)
            or DOCKER_IMAGE_ID_PATTERN.fullmatch(inspected_id) is None
            or (DOCKER_IMAGE_ID_PATTERN.fullmatch(image_reference) is not None and inspected_id != image_reference)
            or not isinstance(config, dict)
            or config.get("User") != runtime_user
            or config.get("WorkingDir") != image_spec.runtime_working_directory
        ):
            raise ValueError("角色镜像 Config.User/WorkingDir 与中央规格漂移")
        if image_spec.container_runtime is not None and (
            config.get("Entrypoint") != list(image_spec.container_runtime.entrypoint)
            or config.get("Cmd") != list(image_spec.container_runtime.command)
        ):
            raise ValueError("离线角色镜像 Entrypoint/Cmd 与中央规格漂移")
        if image_spec.compose_runtime is not None:
            expected_entrypoint = (
                list(image_spec.compose_runtime.entrypoint)
                if image_spec.compose_runtime.entrypoint is not None
                else None
            )
            if config.get("Entrypoint") != expected_entrypoint:
                raise ValueError("服务角色镜像 Entrypoint 与中央规格漂移")
        excluded_modules = tuple(
            sorted(
                {
                    module
                    for sibling_role, sibling_spec in deployment_image_specs_by_role().items()
                    if sibling_role != image_role and sibling_spec.runtime_module_contract is not None
                    for module in validated_runtime_module_contract(
                        release_root,
                        sibling_role,
                    ).entry_modules
                }
                - set(staging_modules)
            )
        )
        role_application_files = {
            role: _runtime_application_files(spec)
            for role, spec in deployment_image_specs_by_role().items()
            if spec.runtime_module_contract is not None
        }
        required_application_files = role_application_files[image_role]
        excluded_application_files = tuple(
            sorted(
                {path for role, paths in role_application_files.items() if role != image_role for path in paths}
                - set(required_application_files)
            )
        )
        package_roots = tuple(
            sorted(
                package.import_name
                for package in repository_layout_declarations(
                    release_root / "pyproject.toml",
                    repository_root=release_root,
                )
                if package.distribution == "wheel"
            )
        )
        if not package_roots:
            raise ValueError("当前 release 布局缺少正式 wheel import 根")
        probe = _runtime_image_probe(
            package_roots=package_roots,
            staging_modules=staging_modules,
            excluded_staging_modules=excluded_modules,
            required_application_files=required_application_files,
            excluded_application_files=excluded_application_files,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            role=image_role,
        )
        result = run_temporary_container(
            (
                "docker",
                "create",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                (CONTAINER_APPLICATION_ROOT / ".venv" / "bin" / "python").as_posix(),
                inspected_id,
                "-I",
                "-B",
                "-c",
                probe,
            ),
            runner=runner,
            owner=temporary_owner,
            execution_policy=CommandExecutionPolicy(
                hard_timeout_seconds=_RUNTIME_MODULE_SMOKE_TIMEOUT_SECONDS,
                inactivity_timeout_seconds=_RUNTIME_MODULE_SMOKE_TIMEOUT_SECONDS,
                heartbeat_interval_seconds=10,
                progress_label=f"runtime-import-{image_role}",
            ),
        )
        document: object = json.loads(result.stdout)
        if document != {
            "module_count": len(package_roots) + len(staging_modules),
            "package_root_count": len(package_roots),
            "status": "imported",
        }:
            raise ValueError("角色镜像 import smoke 输出漂移")
        return (*package_roots, *staging_modules)
    except TemporaryContainerCleanupError:
        raise
    except (DeploymentControlError, OSError, ValueError) as exc:
        raise control_error(
            "RUNTIME_MODULE_IMPORT_SMOKE_FAILED",
            image_role,
            "角色镜像未通过禁网只读根 staging 模块导入",
            "修复镜像源码闭包或入口依赖后重新构建该角色",
            human_locations=diagnostic_locations(exc),
        ) from exc


def _runtime_image_probe(
    *,
    package_roots: tuple[str, ...],
    staging_modules: tuple[str, ...],
    excluded_staging_modules: tuple[str, ...],
    required_application_files: tuple[str, ...],
    excluded_application_files: tuple[str, ...],
    expected_uid: int,
    expected_gid: int,
    role: str,
) -> str:
    """生成仅消费类型化宿主投影的真实容器运行探针。"""

    expected = json.dumps(
        {
            "excluded_staging_modules": list(excluded_staging_modules),
            "excluded_application_files": list(excluded_application_files),
            "expected_gid": expected_gid,
            "expected_package_roots": list(package_roots),
            "expected_uid": expected_uid,
            "required_application_files": list(required_application_files),
            "role": role,
            "staging_modules": list(staging_modules),
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    application_root = CONTAINER_APPLICATION_ROOT.as_posix()
    virtual_environment = (CONTAINER_APPLICATION_ROOT / ".venv").as_posix()
    interpreter = (CONTAINER_APPLICATION_ROOT / ".venv" / "bin" / "python").as_posix()
    return f"""import importlib
import json
import os
import pathlib
import socket
import sys
from app.filesystem.runtime_source_verifier import (
    verify_read_only_runtime_root,
    verify_runtime_container_filesystem,
)
from app.policies.material_readiness import load_default_material_readiness_registry

expected = {expected}
if sys.executable != {interpreter!r} or sys.prefix != {virtual_environment!r}:
    raise SystemExit(10)
if pathlib.Path.cwd().as_posix() != {application_root!r}:
    raise SystemExit(11)
if os.geteuid() != expected["expected_uid"] or os.getegid() != expected["expected_gid"]:
    raise SystemExit(12)
status = {{
    key.rstrip(":"): value.strip()
    for key, value in (
        line.split(None, 1)
        for line in pathlib.Path("/proc/self/status").read_text(encoding="utf-8").splitlines()
        if line.split(None, 1)[0].rstrip(":") in {{"CapEff", "NoNewPrivs"}}
    )
}}
if status != {{"CapEff": "0000000000000000", "NoNewPrivs": "1"}}:
    raise SystemExit(13)
if tuple(sorted(name for _index, name in socket.if_nameindex())) != ("lo",):
    raise SystemExit(14)
if tuple(pathlib.Path("/tmp").glob("*-runtime-source-manifest.json")):
    raise SystemExit(15)
modules = verify_runtime_container_filesystem(
    pathlib.Path({application_root!r}) / "scripts",
    expected_package_roots=expected["expected_package_roots"],
    staging_modules=expected["staging_modules"],
    excluded_staging_modules=expected["excluded_staging_modules"],
    required_application_files=tuple(
        pathlib.Path(path) for path in expected["required_application_files"]
    ),
    excluded_application_files=tuple(
        pathlib.Path(path) for path in expected["excluded_application_files"]
    ),
    expected_uid=expected["expected_uid"],
    expected_gid=expected["expected_gid"],
)
verify_read_only_runtime_root(pathlib.Path({application_root!r}) / "scripts")
load_default_material_readiness_registry()
package_root_count = len(expected["expected_package_roots"])
for module in modules[:package_root_count]:
    importlib.import_module(module)
sys.path.insert(0, {application_root!r})
for module in modules[package_root_count:]:
    importlib.import_module(module)
print(json.dumps(
    {{
        "module_count": len(modules),
        "package_root_count": len(expected["expected_package_roots"]),
        "status": "imported",
    }},
    sort_keys=True,
    separators=(",", ":"),
))
"""


def _verify_runtime_validation_command(
    *,
    image_spec: DeploymentImageSpec,
    image_id: str,
    runner: CommandRunner,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> tuple[str, ...]:
    """以镜像真实用户和工作目录执行中央登记的只读 ``--help`` 入口。"""

    command = image_spec.runtime_validation_command
    if command is None or command[-1] != "--help":
        raise control_error(
            "RUNTIME_IMAGE_VALIDATION_COMMAND_INVALID",
            image_spec.role,
            "角色镜像缺少中央登记的 --help 验收入口",
            "修复 DeploymentImageSpec 运行命令真源",
        )
    try:
        run_temporary_container(
            (
                "docker",
                "create",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                command[0],
                image_id,
                *command[1:],
            ),
            runner=runner,
            owner=temporary_owner,
            execution_policy=CommandExecutionPolicy(
                hard_timeout_seconds=_RUNTIME_MODULE_SMOKE_TIMEOUT_SECONDS,
                inactivity_timeout_seconds=_RUNTIME_MODULE_SMOKE_TIMEOUT_SECONDS,
                heartbeat_interval_seconds=10,
                progress_label=f"runtime-help-{image_spec.role}",
            ),
        )
    except TemporaryContainerCleanupError:
        raise
    except DeploymentControlError as exc:
        raise control_error(
            "RUNTIME_IMAGE_VALIDATION_COMMAND_FAILED",
            image_spec.role,
            "角色镜像中央 --help 入口执行失败",
            "修复镜像入口及其最小依赖后重新构建",
            human_locations=diagnostic_locations(exc),
        ) from exc
    return command


def _compose_args(
    context: DeploymentPlanContext,
    *arguments: str,
    include_override: bool = True,
) -> tuple[str, ...]:
    """构造绑定 release env、Compose 真源和可选候选覆盖的命令前缀。

    参数:
        context（DeploymentPlanContext）表示 release 与候选文件的精确路径。
        arguments（str）表示追加到 ``docker compose`` 后的独立参数。
        include_override（bool）表示是否加载候选网络覆盖文件。

    返回:
        tuple[str, ...]: 可直接交给无 shell 命令执行器的 Compose 参数序列。
    """

    result = [
        "docker",
        "compose",
        "--env-file",
        str(context.release_layout.resolved_environment),
    ]
    for path in context.runtime_policy.policy.compose.files(
        context.release_root,
        override_file=context.candidate_layout.compose_override if include_override else None,
    ):
        result.extend(("-f", str(path)))
    result.extend(arguments)
    return tuple(result)


def _plan_image_name(plan: Mapping[str, Any], role: str) -> str:
    """读取 plan 为一个登记角色冻结的唯一镜像引用。

    参数:
        plan（Mapping[str, Any]）表示包含镜像身份映射的冻结计划。
        role（str）表示中央镜像规格中的稳定职责。

    返回:
        str: 同时绑定提交与构建配方摘要的镜像名称和标签。

    异常:
        DeploymentControlError: plan 未登记该中央镜像职责时抛出。
    """

    build = plan.get("build")
    images = build.get("images") if isinstance(build, dict) else None
    image = images.get(role) if isinstance(images, dict) else None
    if role not in deployment_image_specs_by_role() or not isinstance(image, str) or not image:
        raise control_error(
            "PLAN_IMAGE_IDENTITY_INVALID",
            role,
            "plan 缺少中央镜像职责的唯一引用",
            "使用未修改的登记 plan",
        )
    return image


def plan_builder(plan: Mapping[str, Any]) -> Mapping[str, Any]:
    """读取并闭合当前 plan 的专用 Buildx builder 合同。

    参数:
        plan（Mapping[str, Any]）表示 candidate 持久化的未信任部署计划。

    返回:
        Mapping[str, Any]: 名称、驱动、工具版本、BuildKit 摘要、load 与缓存策略均闭合的 builder 对象。
    """

    build = plan.get("build")
    builder = build.get("builder") if isinstance(build, dict) else None
    cache = builder.get("cache") if isinstance(builder, dict) else None
    if (
        plan.get("schema") != PLAN_SCHEMA
        or not isinstance(builder, dict)
        or set(builder) != {"name", "driver", "buildx_version", "buildkit_image", "load", "cache"}
        or not isinstance(builder.get("name"), str)
        or _SAFE_REF_PATTERN.fullmatch(str(builder["name"])) is None
        or builder.get("driver") != "docker-container"
        or not isinstance(builder.get("buildx_version"), str)
        or not isinstance(builder.get("buildkit_image"), str)
        or SHA256_HEX_PATTERN.search(str(builder["buildkit_image"])) is None
        or builder.get("load") is not True
        or cache
        != {
            "max_used_space": BUILDER_MAX_USED_SPACE,
            "reserved_space": BUILDER_RESERVED_SPACE,
        }
    ):
        raise control_error(
            "BUILDX_PLAN_CONTRACT_INVALID",
            "build.builder",
            "当前 plan 缺少专用 Buildx builder 闭合合同",
            "使用未修改的 candidate plan",
        )
    return builder


def _project_builder_runtime_evidence(
    plan: Mapping[str, Any],
    runner: CommandRunner,
) -> dict[str, object]:
    """只读闭合计划的镜像供应身份：预制包描述或 Buildx、BuildKit 和 registry 边界。

    参数:
        plan（Mapping[str, Any]）表示冻结包或构建供应链身份的当前计划。
        runner（CommandRunner）表示源码计划执行 Buildx 与 Docker 只读查询的命令边界。

    返回:
        dict[str, object]: 包描述和镜像摘要，或不含完整容器 ID 的 builder 与 registry 身份摘要。
    """

    package = plan_package_input(plan)
    if package is not None:
        return {
            "input_kind": "prebuilt-package",
            "description_sha256": package["description_sha256"],
            "images_digest": sha256_bytes(canonical_json_bytes(plan["build"]["prebuilt"])),
        }
    builder = plan_builder(plan)
    expected_version = str(builder["buildx_version"])
    if not buildx_version_matches(runner, expected_version=expected_version):
        raise control_error(
            "BUILDX_VERSION_MISMATCH",
            "docker buildx",
            "宿主 Buildx 版本与候选冻结合同不一致",
            "恢复本计划登记的 Buildx 版本并核对实际版本输出",
        )
    try:
        registry_config = resolve_engine_buildkit_registry_config(runner)
        identity = resolve_project_builder_identity(
            runner,
            builder_name=str(builder["name"]),
            buildkit_image=str(builder["buildkit_image"]),
        )
        registry_matches = project_builder_registry_config_matches(
            runner,
            container_id=identity.container_id,
            expected=registry_config,
        )
    except (BuildkitRegistryConfigError, BuildxIdentityError) as exc:
        raise control_error(
            "BUILDX_BUILDER_IDENTITY_DRIFT",
            "project builder",
            "项目专用 builder 的登记、容器、镜像或 mirror 身份无法闭合",
            "核对原候选登记的 builder、BuildKit 镜像及 registry mirror 身份",
        ) from exc
    if not registry_matches:
        raise control_error(
            "BUILDKIT_REGISTRY_CONFIG_DRIFT",
            "project builder",
            "项目专用 builder 的 registry mirror 投影发生漂移",
            "核对原候选登记的 builder、BuildKit 镜像及 registry mirror 身份",
        )
    try:
        verify_project_builder_nested_mtu(
            runner,
            container_id=identity.container_id,
        )
    except BuildxIdentityError as exc:
        raise control_error(
            "BUILDX_BUILDER_IDENTITY_DRIFT",
            "project builder",
            "项目专用 builder 与宿主所选 IPv4 默认出口的 MTU 证据无法闭合",
            "不停止服务；核对宿主默认路由、iproute2/nsenter 及 BuildKit 的网络归属、MTU 与 MSS",
        ) from exc
    return {
        "builder_name": identity.builder_name,
        "buildkit_image_identity_digest": sha256_bytes(identity.image_id.encode("utf-8")),
        "worker_id_count": identity.worker_id_count,
        "worker_label_count": identity.worker_label_count,
        "container_label_count": identity.container_label_count,
        "registry_mirror_count": registry_config.mirror_count,
    }


def _ensure_project_builder(
    context: DeploymentPlanContext,
    runner: CommandRunner,
) -> Mapping[str, object]:
    """创建或验证项目专用、无公开端口的 docker-container builder。

    参数:
        context（DeploymentPlanContext）表示绑定当前 builder 合同的候选计划上下文。
        runner（CommandRunner）表示执行 Buildx 版本、创建、启动和容器 inspect 的命令执行器。

    返回:
        Mapping[str, object]: 已验证 builder 名称、驱动、BuildKit 摘要及无公开端口证据。
    """

    builder = plan_builder(context.plan)
    return _ensure_project_builder_contract(
        runner=runner,
        name=str(builder["name"]),
        buildkit_image=str(builder["buildkit_image"]),
        expected_version=str(builder["buildx_version"]),
        configuration_root=getattr(context, "candidate_root", None),
    )


def _ensure_project_builder_contract(
    *,
    runner: CommandRunner,
    name: str,
    buildkit_image: str,
    expected_version: str,
    configuration_root: Path | None,
) -> Mapping[str, object]:
    """按显式供应链身份创建或复核同名项目 Buildx builder。"""

    if _SAFE_REF_PATTERN.fullmatch(name) is None:
        raise control_error(
            "BUILDX_BUILDER_CONTRACT_INVALID",
            "project builder",
            "builder 名称不符合闭合合同",
            "使用安全 builder 名称",
        )
    if not buildx_version_matches(runner, expected_version=expected_version):
        raise control_error(
            "BUILDX_VERSION_MISMATCH",
            "docker buildx",
            "宿主 Buildx 版本与供应链合同不一致",
            "安装合同声明的 Buildx 版本后重试",
        )
    try:
        registry_config = resolve_engine_buildkit_registry_config(runner)
    except BuildkitRegistryConfigError as exc:
        raise control_error(
            "BUILDKIT_REGISTRY_CONFIG_INVALID",
            "docker registry mirrors",
            "宿主 registry mirror 无法安全投影到专用 BuildKit",
            "修复 Docker Engine mirror URL 后重新执行 candidate",
        ) from exc

    try:
        create_required = not project_builder_registration_exists(
            runner,
            builder_name=name,
        )
    except BuildxIdentityError as exc:
        raise control_error(
            "BUILDX_BUILDER_LOOKUP_FAILED",
            "project builder",
            "项目专用 builder 的结构化登记清单不可验证",
            "保持现网并核对 Docker/Buildx 配置存储与本地 daemon",
        ) from exc
    if not create_required:
        try:
            identity = _bootstrap_and_resolve_project_builder(
                runner,
                name=name,
                buildkit_image=buildkit_image,
            )
        except BuildxWorkerNetworkDriftError:
            _require_builder_configuration_root(configuration_root)
            _remove_project_builder_for_recreation(
                runner,
                name=name,
                failure_code="BUILDX_WORKER_NETWORK_DRIFT",
                failure_detail=(
                    "专用 builder 的 daemon 启动命令（含 worker bridge 与 entitlement）" "安全漂移且无法无状态重建"
                ),
                remediation="保持现网并核对登记 builder 的 BuildKit daemon 参数",
                state_policy="discard",
            )
            create_required = True
        else:
            if not project_builder_registry_config_matches(
                runner,
                container_id=identity.container_id,
                expected=registry_config,
            ):
                _require_builder_configuration_root(configuration_root)
                _remove_project_builder_for_recreation(
                    runner,
                    name=name,
                    failure_code="BUILDKIT_REGISTRY_CONFIG_DRIFT",
                    failure_detail="专用 builder 的 registry 配置漂移且无法保留缓存重建",
                    remediation="保持现网并核对登记 builder 与 Docker Engine mirror",
                    state_policy="preserve",
                )
                create_required = True
    if create_required:
        configuration_root = _require_builder_configuration_root(configuration_root)
        _create_project_builder(
            runner,
            name=name,
            buildkit_image=buildkit_image,
            registry_config=registry_config,
            configuration_root=configuration_root,
        )
        try:
            identity = _bootstrap_and_resolve_project_builder(
                runner,
                name=name,
                buildkit_image=buildkit_image,
            )
        except BuildxWorkerNetworkDriftError as exc:
            raise control_error(
                "BUILDX_BUILDER_IDENTITY_DRIFT",
                "project builder",
                "新建专用 builder 未采用冻结的 daemon 启动命令（含 worker bridge 与 entitlement）",
                "核对 Buildx 是否保留登记的 BuildKit daemon 参数",
            ) from exc
        if not project_builder_registry_config_matches(
            runner,
            container_id=identity.container_id,
            expected=registry_config,
        ):
            raise control_error(
                "BUILDKIT_REGISTRY_CONFIG_DRIFT",
                "project builder",
                "新建专用 builder 未使用宿主 registry mirror 投影",
                "保持现网并核对 Buildx 配置复制与 BuildKit 启动证据",
            )
    try:
        ensure_project_builder_nested_mtu(
            runner,
            container_id=identity.container_id,
        )
    except BuildkitNestedMtuRollbackError as exc:
        raise control_error(
            "BUILDKIT_NESTED_MTU_ROLLBACK_UNKNOWN",
            "project builder",
            "项目专用 builder 的出口 MTU 或 MSS 规则动作后无法证明恢复到原状态",
            "停止候选构建并核对该 BuildKit 的网络归属、出口 MTU 与 mangle FORWARD",
        ) from exc
    except BuildxIdentityError as exc:
        raise control_error(
            "BUILDX_BUILDER_IDENTITY_DRIFT",
            "project builder",
            "项目专用 builder 与宿主所选 IPv4 默认出口的 MTU 证据无法闭合",
            "保持现网并核对宿主默认路由、iproute2/nsenter 及 BuildKit 的网络归属、MTU 与 MSS",
        ) from exc
    return {
        "name": name,
        "driver": "docker-container",
        "buildkit_image_digest": buildkit_image.rsplit("@", 1)[-1],
        "registry_mirror_count": registry_config.mirror_count,
        "public_ports": False,
    }


def _require_builder_configuration_root(configuration_root: Path | None) -> Path:
    """在移除漂移 builder 前证明同轮重建已有绝对临时配置根。"""

    if configuration_root is None or not configuration_root.is_absolute():
        raise control_error(
            "BUILDX_BUILDER_CONTRACT_INVALID",
            "project builder",
            "新建 builder 缺少绝对临时配置根",
            "提供候选私有根或仓库外 EvidenceRoot",
        )
    return configuration_root


def _remove_project_builder_for_recreation(
    runner: CommandRunner,
    *,
    name: str,
    failure_code: str,
    failure_detail: str,
    remediation: str,
    state_policy: Literal["discard", "preserve"],
) -> None:
    """按漂移类别决定是否保留 BuildKit 状态卷，再原位重建同名 builder。"""

    state_arguments = ("--keep-state",) if state_policy == "preserve" else ()
    removed = runner.run(
        (
            "docker",
            "buildx",
            "rm",
            "--force",
            *state_arguments,
            name,
        ),
        check=False,
    )
    if removed.returncode != 0:
        raise control_error(
            failure_code,
            "project builder",
            failure_detail,
            remediation,
        )


def _create_project_builder(
    runner: CommandRunner,
    *,
    name: str,
    buildkit_image: str,
    registry_config: BuildkitRegistryConfig,
    configuration_root: Path,
) -> None:
    """用 root-only 临时配置创建登记 builder，随后立即移除地址材料。

    参数:
        runner（CommandRunner）表示执行精确 Buildx 创建命令的边界。
        name（str）表示 plan 冻结的项目专用 builder 名称。
        buildkit_image（str）表示供应链锁冻结的 BuildKit 完整 digest 引用。
        registry_config（BuildkitRegistryConfig）表示当前 Engine mirror 的受控投影。
        configuration_root（Path）表示仅承载本次临时 BuildKit 配置的绝对私有目录。

    异常:
        DeploymentControlError: Buildx 未能登记 builder 时抛出；临时文件仍先执行清理。
    """

    config_path = configuration_root / ".buildkitd.toml"
    atomic_write(config_path, registry_config.rendered_bytes(), mode=0o600)
    try:
        created = runner.run(
            (
                "docker",
                "buildx",
                "create",
                "--name",
                name,
                "--driver",
                "docker-container",
                "--driver-opt",
                f"image={buildkit_image}",
                "--buildkitd-flags",
                PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
                "--buildkitd-config",
                str(config_path),
                PROJECT_BUILDER_DOCKER_ENDPOINT,
            ),
            check=False,
        )
    finally:
        with contextlib.suppress(FileNotFoundError):
            config_path.unlink()
    if created.returncode != 0:
        raise control_error(
            "BUILDX_BUILDER_CREATE_FAILED",
            "project builder",
            "项目专用 builder 创建失败",
            "保留现网并核对 Docker/Buildx 能力",
        )


def _bootstrap_and_resolve_project_builder(
    runner: CommandRunner,
    *,
    name: str,
    buildkit_image: str,
) -> BuildxBuilderIdentity:
    """启动登记 builder，并闭合唯一 BuildKit 容器与锁定镜像身份。

    参数:
        runner（CommandRunner）表示执行启动与结构化身份查询的边界。
        name（str）表示 plan 冻结的项目专用 builder 名称。
        buildkit_image（str）表示必须匹配容器和镜像 inspect 的完整 digest 引用。

    返回:
        BuildxBuilderIdentity: 已闭合登记节点、容器、镜像和 worker 证据的身份。

    异常:
        DeploymentControlError: builder 无法启动或身份发生漂移时抛出。
    """

    bootstrapped = runner.run(
        ("docker", "buildx", "inspect", "--bootstrap", name),
        check=False,
    )
    if bootstrapped.returncode != 0:
        raise control_error(
            "BUILDX_BUILDER_INVALID",
            "project builder",
            "项目 builder 无法完成受控启动",
            "不使用默认 builder；核对登记 builder 身份",
        )
    try:
        return resolve_project_builder_identity(
            runner,
            builder_name=name,
            buildkit_image=buildkit_image,
        )
    except BuildxWorkerNetworkDriftError:
        raise
    except BuildxIdentityError as exc:
        raise control_error(
            "BUILDX_BUILDER_IDENTITY_DRIFT",
            "project builder",
            "Buildx 登记与唯一 BuildKit 容器的身份无法闭合",
            "停止构建并核对专用 builder、镜像及容器证据",
        ) from exc


def _prepare_base_contexts(source_root: Path, asset_root: Path, image_spec: DeploymentImageSpec) -> dict[str, str]:
    """从构建族根的实际基础镜像关系核验 OCI，统一缺件与不安全输入诊断。"""
    try:
        return base_image_contexts(
            source_root,
            asset_root,
            tuple(binding.supply_chain_key for binding in image_spec.external_base_images),
        )
    except (OSError, ValueError, AssetPreparationError) as exc:
        raise control_error(
            "IMAGE_BUILD_INPUT_INCOMPLETE",
            image_spec.role,
            "基础镜像 OCI 缺失、内容变化或来源不安全",
            "通过 assets prepare 补齐原锁基础镜像资产后重试",
        ) from exc


def _prepare_backend_context(source_root: Path, asset_root: Path, context_root: Path) -> Path:
    """把原资产校验失败转换为构建阶段诊断，不修改原资产或联网补齐。"""
    try:
        return prepare_backend_dependency_context(source_root, asset_root, context_root)
    except (OSError, ValueError, AssetPreparationError) as exc:
        raise control_error(
            "IMAGE_BUILD_INPUT_INCOMPLETE",
            "backend-dependencies",
            "后端离线 wheel 缺失、内容变化或来源不安全",
            "通过 assets prepare 补齐本 release 的 backend/build 与 backend/build-system 后重试",
        ) from exc


def _buildx_image_arguments(
    *,
    release_root: Path,
    image_spec: DeploymentImageSpec,
    build_family_root_spec: DeploymentImageSpec,
    builder_name: str,
    image_reference: str,
    build_commit: str,
    build_time: str,
    recipe_digest: str,
    build_sources: Mapping[str, str],
    container_images: Mapping[str, str],
    source_tools: Mapping[str, str],
    build_family_root_image_id: str,
    base_contexts: Mapping[str, str],
    dependency_context: Path | None = None,
) -> tuple[str, ...]:
    """从中央镜像规格形成 candidate 与 CI 共用的唯一 Buildx argv。"""

    derived_specs = deployment_input_specs_by_derived_value_kind()
    if set(base_contexts) != {binding.supply_chain_key for binding in build_family_root_spec.external_base_images}:
        raise control_error(
            "IMAGE_BUILD_INPUT_INCOMPLETE",
            image_spec.role,
            "基础镜像离线输入与当前构建规格不一致",
            "通过 assets prepare 补齐原锁 OCI 输入后重试",
        )
    arguments = [
        "docker",
        "buildx",
        "build",
        "--builder",
        builder_name,
        "--load",
        "--progress=plain",
        "--file",
        str(release_root / image_spec.dockerfile),
        "--target",
        image_spec.build_target,
        "--build-arg",
        f"{derived_specs['build_commit'].name}={build_commit}",
        "--build-arg",
        f"{derived_specs['build_time'].name}={build_time}",
        "--build-arg",
        f"{derived_specs['build_recipe_digest'].name}={recipe_digest}",
        "--tag",
        image_reference,
    ]
    try:
        for environment_name in build_family_root_spec.build_source_environment_names:
            arguments.extend(
                (
                    "--build-arg",
                    f"{environment_name}={build_sources[environment_name]}",
                )
            )
        for image_binding in build_family_root_spec.external_base_images:
            arguments.extend(
                (
                    "--build-arg",
                    f"{image_binding.build_argument}=" f"{container_images[image_binding.supply_chain_key]}",
                )
            )
        for source_tool_binding in build_family_root_spec.source_tools:
            arguments.extend(
                (
                    "--build-arg",
                    f"{source_tool_binding.build_argument}=" f"{source_tools[source_tool_binding.supply_chain_key]}",
                )
            )
    except KeyError as exc:
        raise control_error(
            "IMAGE_BUILD_INPUT_INCOMPLETE",
            image_spec.role,
            "镜像构建源或供应链锁定输入缺失",
            "从当前 env.template 与供应链锁重新形成构建输入",
        ) from exc
    if image_spec.build_family_root_role is not None:
        if image_spec.build_family_root_image_id_build_argument is None:
            raise control_error(
                "IMAGE_RECIPE_INVALID",
                image_spec.role,
                "构建族根镜像身份参数未闭合",
                "修复 DeploymentImageSpec 后重试",
            )
        arguments.extend(
            (
                "--build-arg",
                f"{image_spec.build_family_root_image_id_build_argument}=" f"{build_family_root_image_id}",
            )
        )
    if image_spec.runtime_module_contract is not None:
        if dependency_context is None:
            raise control_error(
                "IMAGE_BUILD_INPUT_INCOMPLETE",
                image_spec.role,
                "后端构建缺少已核验的离线 wheel context",
                "先准备原锁所选的构建资产",
            )
        arguments.extend(("--build-context", f"{DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT}={dependency_context}"))
    elif build_family_root_spec.source_tools:
        if dependency_context is None:
            raise control_error(
                "IMAGE_BUILD_INPUT_INCOMPLETE",
                image_spec.role,
                "源码工具构建缺少已核验的离线模块缓存",
                "先准备原锁所选的源码工具资产",
            )
        arguments.extend(("--build-context", f"{DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT}={dependency_context}"))
    for binding in build_family_root_spec.external_base_images:
        key = binding.supply_chain_key
        arguments.extend(
            (
                "--build-context",
                f"{container_images[key]}={base_contexts[key]}",
            )
        )
    # 基础镜像按原不可变引用绑定已核 OCI，所有正式 RUN 禁网，缺件不回退联网。
    arguments.extend(("--network", "none"))
    arguments.append(str(release_root))
    return tuple(arguments)


def _build_image(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    role: str,
    *,
    build_family_root_image_id: str | None = None,
    ensured_project_builder: Mapping[str, object] | None = None,
) -> None:
    """构建或严格复用一个 plan 唯一镜像，运行检查由候选事务在登记内容 ID 后执行。

    参数:
        context（DeploymentPlanContext）表示 release 快照、配方摘要和镜像标签。
        runner（CommandRunner）表示执行一次 Docker build 的命令边界。
        role（str）表示需要构建的中央镜像职责。
        build_family_root_image_id（str | None）表示成员角色必须通过 OCI 标签绑定的规范构建族根镜像
            ID；根角色必须为空。
        ensured_project_builder（Mapping[str, object] | None）表示同一候选镜像阶段已经闭合的 builder；
            直接调用未提供时，本函数会在任何本地镜像复用判断前自行闭合一次。

    异常:
        DeploymentControlError: 角色、构建族根绑定、供应链投影或既有镜像身份不闭合时抛出。
    """

    image_specs = deployment_image_specs_by_role()
    image_spec = image_specs.get(role)
    if image_spec is None:
        raise control_error(
            "IMAGE_ROLE_UNKNOWN",
            role,
            "构建阶段引用了未登记镜像角色",
            "修复 DeploymentImageSpec 阶段引用",
        )
    build_family_root_spec = (
        image_specs[image_spec.build_family_root_role] if image_spec.build_family_root_role is not None else image_spec
    )
    validated_build_family_root_image_id = _validated_build_family_root_image_id(
        image_spec,
        build_family_root_image_id,
    )
    builder = (
        ensured_project_builder if ensured_project_builder is not None else _ensure_project_builder(context, runner)
    )
    image = _plan_image_name(context.plan, role)
    reusable_image_id = _verified_image_id(
        context,
        runner,
        role,
        expected_build_family_root_image_id=build_family_root_image_id,
        allow_absent=True,
    )
    if reusable_image_id:
        return
    build = context.plan["build"]
    supply_chain_inputs = load_supply_chain_build_inputs(context.release_root)
    dependency_context = None
    configured_root = context.profile.get("OFFLINE_ASSET_ROOT", "")
    asset_root = Path(configured_root) if configured_root else default_asset_root()
    base_contexts = _prepare_base_contexts(context.release_root, asset_root, build_family_root_spec)
    if image_spec.runtime_module_contract is not None:
        dependency_context = _prepare_backend_context(
            context.release_root,
            asset_root,
            context.candidate_root / DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
        )
    elif build_family_root_spec.source_tools:
        try:
            dependency_context = source_dependency_context(
                context.release_root,
                asset_root,
                tuple(binding.supply_chain_key for binding in build_family_root_spec.source_tools),
                builder_images=tuple(
                    binding.supply_chain_key
                    for binding in build_family_root_spec.external_base_images
                    if binding.toolchain_version_field == "go"
                ),
            )
        except (OSError, ValueError, AssetPreparationError) as exc:
            raise control_error(
                "IMAGE_BUILD_INPUT_INCOMPLETE",
                image_spec.role,
                "源码工具离线缓存缺失、内容变化或来源不安全",
                "通过 assets prepare 补齐对应源码工具资产后重试",
            ) from exc
    arguments = _buildx_image_arguments(
        release_root=context.release_root,
        image_spec=image_spec,
        build_family_root_spec=build_family_root_spec,
        builder_name=str(builder["name"]),
        image_reference=image,
        build_commit=str(context.plan["source"]["commit"]),
        build_time=str(build["build_time"]),
        recipe_digest=str(build["recipe_digest"]),
        build_sources=context.candidate_environment,
        container_images=supply_chain_inputs.container_images,
        source_tools=supply_chain_inputs.source_tools,
        build_family_root_image_id=validated_build_family_root_image_id,
        base_contexts=base_contexts,
        dependency_context=dependency_context,
    )
    try:
        runner.run(
            arguments,
            execution_policy=CommandExecutionPolicy(
                hard_timeout_seconds=_IMAGE_BUILD_HARD_TIMEOUT_SECONDS,
                inactivity_timeout_seconds=_IMAGE_BUILD_INACTIVITY_TIMEOUT_SECONDS,
                heartbeat_interval_seconds=_IMAGE_BUILD_HEARTBEAT_SECONDS,
                progress_label=f"build-{role}",
            ),
        )
    except DeploymentControlError as exc:
        raise control_error(
            "IMAGE_BUILD_FAILED",
            role,
            "登记镜像构建命令未成功完成",
            "保留该 plan 阶段证据并修复构建输入或宿主能力后重试",
            human_locations=diagnostic_locations(exc),
        ) from exc


def _verified_image_id(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    role: str,
    *,
    expected_build_family_root_image_id: str | None = None,
    allow_absent: bool = False,
) -> str:
    """验证一个登记镜像并返回其精确 Docker ID。

    参数:
        context（DeploymentPlanContext）表示 plan 镜像引用与冻结构建身份。
        runner（CommandRunner）表示执行精确 Docker inspect 的命令边界。
        role（str）表示待验证镜像的稳定职责。
        expected_build_family_root_image_id（str | None）表示成员角色应通过 OCI 标签绑定的规范构建族根
            镜像 ID；根角色必须为空。
        allow_absent（bool）表示镜像缺失或标签漂移时是否返回空串以触发重建。

    返回:
        str: 身份完全匹配时的镜像 ID；允许缺失且不可复用时为空串。
    """

    expected = _expected_image_labels(
        context.plan,
        role,
        build_family_root_image_id=expected_build_family_root_image_id,
    )
    image_id = inspect_image_identity(
        runner,
        image=_plan_image_name(context.plan, role),
        role=role,
        expected_labels=expected,
        allow_absent=allow_absent,
    )
    if (image_id and plan_package_input(context.plan) is not None
            and image_id != context.plan["build"]["prebuilt"][role]["image_id"]):
        raise control_error(
            "PREBUILT_IMAGE_IDENTITY_DRIFT", role, "实例镜像未匹配原包固定的内容 ID",
            "保留原计划并恢复同一包镜像，不接受只有相同标签的替代镜像",
        )
    return image_id


def _load_prebuilt_image(
    context: DeploymentPlanContext, runner: CommandRunner, role: str,
    *, build_family_root_image_id: str | None = None,
) -> str:
    """从已登记包原件载入固定 ID，只为本实例创建计划 tag，始终沿原标签与运行验收。"""

    if plan_package_input(context.plan) is None:
        raise ValueError("预制镜像只能由包计划消费")
    from scripts.common.deployment_package import verify_image_archive

    image = context.plan["build"]["prebuilt"][role]
    target = _plan_image_name(context.plan, role)
    observed = runner.run(("docker", "image", "inspect", target), check=False)
    target_exists = observed.returncode == 0
    if target_exists:
        try:
            target_id = single_inspect_document(observed.stdout)["Id"]
        except (KeyError, ValueError, TypeError) as exc:
            raise control_error(
                "PREBUILT_TAG_OCCUPIED", role, "实例镜像 tag 无法证明归属", "保持原引用并核对占用",
            ) from exc
        if target_id != image["image_id"]:
            raise control_error("PREBUILT_TAG_OCCUPIED", role, "实例镜像 tag 已指向其它内容", "保持原引用并核对占用")
    else:
        if not docker_image_tag_absent(runner, target):
            raise control_error(
                "PREBUILT_TAG_QUERY_FAILED", role, "实例镜像 tag 的缺失无法正向证明",
                "保持原引用，恢复 Docker 查询后沿原计划继续",
            )
    expected_labels = _expected_image_labels(context.plan, role,
                                             build_family_root_image_id=build_family_root_image_id)
    image_id = inspect_image_identity(runner, image=image["image_id"], role=role,
                                      expected_labels=expected_labels, allow_absent=True)
    if not image_id:
        archive = context.release_root / image["archive"]
        try:
            verify_image_archive(archive, image["image_id"])
        except (OSError, ValueError) as exc:
            raise control_error(
                "PREBUILT_IMAGE_ARCHIVE_INVALID", role, "预制镜像原件缺失或内容、tag 边界无法验真",
                "恢复原包登记的镜像原件；保留原 plan 继续候选验收",
            ) from exc
        runner.run(("docker", "image", "load", "--input", str(archive)))
        image_id = inspect_image_identity(runner, image=image["image_id"], role=role,
                                          expected_labels=expected_labels, allow_absent=False)
    if image_id != image["image_id"]:
        raise control_error(
            "PREBUILT_IMAGE_IDENTITY_DRIFT", role, "本地镜像 ID 未与包的固定内容身份一致",
            "核对原发行包和镜像内容，不重标来源不明镜像",
        )
    if not target_exists:
        runner.run(("docker", "image", "tag", image_id, target))
    return _verified_image_id(context, runner, role,
                              expected_build_family_root_image_id=build_family_root_image_id)


def _expected_image_labels(
    plan: Mapping[str, Any],
    role: str,
    *,
    build_family_root_image_id: str | None = None,
) -> dict[str, object]:
    """从冻结 plan 派生一个镜像的完整 OCI 身份标签。

    参数:
        plan（Mapping[str, Any]）表示包含源码和构建身份的冻结计划。
        role（str）表示中央镜像规格中的稳定职责。
        build_family_root_image_id（str | None）表示成员角色需要额外绑定的规范构建族根镜像 ID，不代表
            文件层继承；根角色必须为空。

    返回:
        dict[str, object]: OCI revision、时间、职责、配方及可选构建族根镜像 ID 标签闭集。

    异常:
        DeploymentControlError: plan 身份、镜像职责或构建族根标签契约不闭合时抛出。
    """

    source = plan.get("source")
    build = plan.get("build")
    if not isinstance(source, dict) or not isinstance(build, dict):
        raise control_error(
            "PLAN_IMAGE_IDENTITY_INVALID",
            role,
            "plan 缺少镜像身份输入",
            "使用未修改的登记 plan",
        )
    expected: dict[str, object] = {
        DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL: source.get("commit"),
        DEPLOYMENT_IMAGE_BUILD_TIME_LABEL: build.get("build_time"),
        DEPLOYMENT_IMAGE_ROLE_LABEL: role,
        DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL: build.get("recipe_digest"),
    }
    spec = deployment_image_specs_by_role().get(role)
    if spec is None:
        raise control_error(
            "IMAGE_ROLE_UNKNOWN",
            role,
            "镜像身份引用了未登记角色",
            "修复 DeploymentImageSpec 后重试",
        )
    validated_build_family_root_image_id = _validated_build_family_root_image_id(
        spec,
        build_family_root_image_id,
    )
    if spec.build_family_root_role is not None:
        if spec.build_family_root_image_id_label is None:
            raise control_error(
                "IMAGE_RECIPE_INVALID",
                role,
                "构建族根镜像身份标签未闭合",
                "修复 DeploymentImageSpec 后重试",
            )
        expected[spec.build_family_root_image_id_label] = validated_build_family_root_image_id
    return expected


def _validated_build_family_root_image_id(
    image_spec: DeploymentImageSpec,
    image_id: str | None,
) -> str:
    """验证镜像职责与构建族根 image ID 形成严格二选一配对。

    参数:
        image_spec（DeploymentImageSpec）表示待构建或复核的中央镜像规格。
        image_id（str | None）表示调用方提供的构建族根 Docker 内容 ID。

    返回:
        str: 成员角色的规范 Docker image ID；根角色返回仅供内部条件分支使用的空串。

    异常:
        DeploymentControlError: 根角色携带 ID，或成员角色缺少规范 ``sha256:<64 hex>`` ID 时抛出。
    """

    if image_spec.build_family_root_role is None:
        if image_id is not None:
            raise control_error(
                "IMAGE_BUILD_FAMILY_IDENTITY_INVALID",
                image_spec.role,
                "构建族根角色不得绑定自身镜像 ID",
                "修复镜像阶段与 DeploymentImageSpec 的参数投影",
            )
        return ""
    if not isinstance(image_id, str) or DOCKER_IMAGE_ID_PATTERN.fullmatch(image_id) is None:
        raise control_error(
            "IMAGE_BUILD_FAMILY_IDENTITY_INVALID",
            image_spec.role,
            "构建族成员缺少规范根镜像 ID",
            "先完成并验证构建族根镜像阶段",
        )
    return image_id


def inspect_image_identity(
    runner: CommandRunner,
    *,
    image: str,
    role: str,
    expected_labels: Mapping[str, object],
    allow_absent: bool,
) -> str:
    """读取一个精确镜像引用并验证 ID 与全部冻结标签。

    参数:
        runner（CommandRunner）表示执行 Docker image inspect 的命令边界。
        image（str）表示 plan 登记的完整镜像引用。
        role（str）表示诊断中使用的镜像职责。
        expected_labels（Mapping[str, object]）表示必须逐项相等的冻结标签。
        allow_absent（bool）表示缺失或不匹配时是否返回空串供构建阶段重建。

    返回:
        str: 完全匹配时的 Docker 镜像 ID；允许重建时可能为空串。

    异常:
        DeploymentControlError: 不允许缺失时镜像不存在、inspect 非法或标签漂移时抛出。
    """

    inspected = runner.run(
        ("docker", "image", "inspect", image),
        check=False,
    )
    if inspected.returncode != 0:
        if allow_absent:
            return ""
        raise control_error(
            "IMAGE_IDENTITY_MISSING",
            role,
            "计划登记镜像不存在",
            "恢复 plan 登记的原镜像引用与其对应制品",
        )
    try:
        document = single_inspect_document(inspected.stdout)
        image_id = document["Id"]
        config = document["Config"]
        if not isinstance(config, dict):
            raise ValueError("镜像 Config 不是对象")
        labels = config["Labels"]
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "IMAGE_IDENTITY_INVALID",
            role,
            "镜像 inspect 结构不完整",
            "核对登记镜像的 inspect 结果及原始镜像元数据",
        ) from exc
    if (
        not isinstance(image_id, str)
        or DOCKER_IMAGE_ID_PATTERN.fullmatch(image_id) is None
        or not isinstance(labels, dict)
        or any(labels.get(key) != value for key, value in expected_labels.items())
    ):
        if allow_absent:
            return ""
        raise control_error(
            "IMAGE_IDENTITY_DRIFT",
            role,
            "镜像 ID 对应的 OCI 身份或构建配方漂移",
            "核对原镜像的 OCI 标签与冻结构建配方，恢复对应镜像身份",
        )
    return image_id


def _is_link_or_reparse(path: Path, metadata: os.stat_result) -> bool:
    """判断证据目录是否为符号链接或 Windows reparse point。"""

    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    attributes = getattr(metadata, "st_file_attributes", 0)
    return path.is_symlink() or bool(reparse_flag and attributes & reparse_flag)


def _prepare_runtime_image_evidence_root(
    *,
    release_root: Path,
    evidence_root: Path,
) -> Path:
    """在仓库外原子创建本轮唯一、无链接且私有的真实镜像验收目录。"""

    if not release_root.is_absolute() or not evidence_root.is_absolute():
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID",
            "evidence-root",
            "release 与 EvidenceRoot 必须是绝对路径",
            "使用仓库外唯一绝对临时目录",
        )
    lexical_release = Path(os.path.abspath(release_root))
    lexical_evidence = Path(os.path.abspath(evidence_root))
    try:
        release_resolved = lexical_release.resolve(strict=True)
        release_metadata = lexical_release.lstat()
        evidence_parent_resolved = lexical_evidence.parent.resolve(strict=True)
    except OSError as exc:
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID",
            "evidence-root",
            "release 根或 EvidenceRoot 父目录不可读取",
            "恢复真实源码根并在既有仓库外父目录下使用唯一证据目录",
        ) from exc
    if (
        not stat.S_ISDIR(release_metadata.st_mode)
        or _is_link_or_reparse(lexical_release, release_metadata)
        or release_resolved != lexical_release
        or evidence_parent_resolved != lexical_evidence.parent
    ):
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID",
            "evidence-root",
            "release 根或 EvidenceRoot 父链经过链接替换",
            "使用无链接真实目录",
        )
    try:
        lexical_evidence.relative_to(release_resolved)
    except ValueError:
        pass
    else:
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INSIDE_REPOSITORY",
            "evidence-root",
            "真实镜像验收证据目录不得位于源码仓库内",
            "使用系统临时目录中的唯一新目录",
        )

    try:
        lexical_evidence.mkdir(mode=0o700)
        metadata = lexical_evidence.lstat()
    except OSError as exc:
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID",
            "evidence-root",
            "无法原子创建本轮唯一 EvidenceRoot",
            "提供尚不存在且父目录已存在的仓库外路径",
        ) from exc
    try:
        resolved = lexical_evidence.resolve(strict=True)
        entries = tuple(lexical_evidence.iterdir())
    except OSError as exc:
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID",
            "evidence-root",
            "EvidenceRoot 无法稳定枚举",
            "使用无链接空目录",
        ) from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or _is_link_or_reparse(lexical_evidence, metadata)
        or resolved != lexical_evidence
        or entries
        or (
            os.name == "posix"
            and (
                stat.S_IMODE(metadata.st_mode) != 0o700
                or metadata.st_uid != os.geteuid()
                or metadata.st_gid != os.getegid()
            )
        )
    ):
        raise control_error(
            "RUNTIME_IMAGE_EVIDENCE_ROOT_INVALID",
            "evidence-root",
            "EvidenceRoot 不是无链接、私有且为空的唯一目录",
            "使用 mode 0700 的全新仓库外目录",
        )
    return lexical_evidence


def _runtime_image_specs_in_build_order() -> tuple[DeploymentImageSpec, ...]:
    """按构建族根先于成员的顺序返回带 runtime module 合同的角色规格。"""

    specs = deployment_image_specs_by_role()
    selected = {role: spec for role, spec in specs.items() if spec.runtime_module_contract is not None}
    ordered: list[DeploymentImageSpec] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(role: str) -> None:
        """深度优先形成一个角色及其构建族根的稳定顺序。"""

        if role in visited:
            return
        if role in visiting:
            raise RuntimeError("角色运行镜像构建族形成环")
        visiting.add(role)
        spec = selected[role]
        if spec.build_family_root_role is not None:
            if spec.build_family_root_role not in selected:
                raise RuntimeError("角色运行镜像的构建族根未登记 runtime module 合同")
            visit(spec.build_family_root_role)
        visiting.remove(role)
        visited.add(role)
        ordered.append(spec)

    for registered in DEPLOYMENT_IMAGE_SPECS:
        if registered.role in selected:
            visit(registered.role)
    return tuple(ordered)


def build_and_validate_runtime_images(
    *,
    release_root: Path,
    evidence_root: Path,
    builder_name: str,
    runner: CommandRunner,
    asset_root: Path | None = None,
) -> tuple[RuntimeImageBuildResult, ...]:
    """从干净 checkout 真实构建并验收 backend/operations 角色镜像。

    本入口只选择登记 ``runtime_module_contract`` 的镜像，始终实际执行每个 Buildx target，不复用已有
    tag 推断通过。构建族根先验收并冻结 image ID，成员随后以该 ID 形成构建参数和 OCI 标签。

    参数:
        release_root（Path）表示包含干净 Git 身份、部署合同和镜像配方的绝对候选根。
        evidence_root（Path）表示供 BuildKit 配置与本轮验收材料独占使用的仓库外空目录。
        builder_name（str）表示必须满足项目驱动、版本和网络合同的 Buildx builder 名称。
        runner（CommandRunner）表示执行 Git、Docker 与 Buildx 命令并落实超时策略的命令边界。
        asset_root（Path | None）表示显式宿主资产根；为空时使用 assets 唯一平台持久根。

    返回:
        tuple[RuntimeImageBuildResult, ...]: 按构建族根先于成员排列、且已完成镜像身份、模块导入和
            只读入口验收的角色构建结果。

    异常:
        DeploymentControlError: 源码或证据根不安全、构建工具链漂移、真实构建失败、镜像身份或
            运行验收不符合合同时抛出。
        OSError | ValueError | RuntimeError: 仓库合同无法读取，或静态镜像、模块及构建族登记自身
            不闭合时原样传播。

    副作用:
        创建或校验指定 Buildx builder，逐角色构建本地镜像，并在 ``evidence_root`` 写入本轮专属配置。
    """

    prepared_evidence_root = _prepare_runtime_image_evidence_root(
        release_root=release_root,
        evidence_root=evidence_root,
    )
    initial_git_identity = clean_source_git_identity(release_root, runner)
    dependency_context = _prepare_backend_context(
        release_root,
        asset_root or default_asset_root(),
        prepared_evidence_root / DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
    )
    contract = profile_contract(release_root)
    build_source_names = DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
        DEPLOYMENT_IMAGE_SPECS,
        DEPLOYMENT_INPUT_SPECS,
    )
    build_sources = {name: contract.template_values[name] for name in build_source_names}
    recipe_digest = build_recipe_digest(
        release_root,
        build_sources=build_sources,
    )
    image_tag = DEPLOYMENT_IDENTITY_POLICY.image_tag(
        initial_git_identity.commit,
        recipe_digest,
    )
    supply_chain = load_supply_chain_build_inputs(release_root)
    builder = _ensure_project_builder_contract(
        runner=runner,
        name=builder_name,
        buildkit_image=supply_chain.deployment_tools["buildkit_image"],
        expected_version=supply_chain.deployment_tools["buildx_version"],
        configuration_root=prepared_evidence_root,
    )
    identity_plan: dict[str, object] = {
        "source": {"commit": initial_git_identity.commit},
        "build": {
            "build_time": initial_git_identity.commit_time,
            "recipe_digest": recipe_digest,
        },
    }
    image_ids: dict[str, str] = {}
    results: list[RuntimeImageBuildResult] = []
    prepared_bases: dict[str, dict[str, str]] = {}
    for image_spec in _runtime_image_specs_in_build_order():
        build_family_root_spec = (
            deployment_image_specs_by_role()[image_spec.build_family_root_role]
            if image_spec.build_family_root_role is not None
            else image_spec
        )
        root_image_id = (
            image_ids[image_spec.build_family_root_role] if image_spec.build_family_root_role is not None else None
        )
        validated_root_image_id = _validated_build_family_root_image_id(
            image_spec,
            root_image_id,
        )
        image_reference = f"{image_spec.repository}:{image_tag}"
        if build_family_root_spec.role not in prepared_bases:
            prepared_bases[build_family_root_spec.role] = _prepare_base_contexts(
                release_root,
                asset_root or default_asset_root(),
                build_family_root_spec,
            )
        arguments = _buildx_image_arguments(
            release_root=release_root,
            image_spec=image_spec,
            build_family_root_spec=build_family_root_spec,
            builder_name=str(builder["name"]),
            image_reference=image_reference,
            build_commit=initial_git_identity.commit,
            build_time=initial_git_identity.commit_time,
            recipe_digest=recipe_digest,
            build_sources=build_sources,
            container_images=supply_chain.container_images,
            source_tools=supply_chain.source_tools,
            build_family_root_image_id=validated_root_image_id,
            base_contexts=prepared_bases[build_family_root_spec.role],
            dependency_context=dependency_context,
        )
        try:
            runner.run(
                arguments,
                execution_policy=CommandExecutionPolicy(
                    hard_timeout_seconds=_IMAGE_BUILD_HARD_TIMEOUT_SECONDS,
                    inactivity_timeout_seconds=_IMAGE_BUILD_INACTIVITY_TIMEOUT_SECONDS,
                    heartbeat_interval_seconds=_IMAGE_BUILD_HEARTBEAT_SECONDS,
                    progress_label=f"build-{image_spec.role}",
                ),
            )
        except DeploymentControlError as exc:
            raise control_error(
                "IMAGE_BUILD_FAILED",
                image_spec.role,
                "登记角色镜像未完成真实 Buildx 构建",
                "保留仓库外证据并修复构建输入或宿主能力",
                human_locations=diagnostic_locations(exc),
            ) from exc
        image_id = inspect_image_identity(
            runner,
            image=image_reference,
            role=image_spec.role,
            expected_labels=_expected_image_labels(
                identity_plan,
                image_spec.role,
                build_family_root_image_id=root_image_id,
            ),
            allow_absent=False,
        )
        image_ids[image_spec.role] = image_id
        verified_modules = _verify_runtime_module_imports(
            release_root,
            image_role=image_spec.role,
            image_reference=image_id,
            runner=runner,
        )
        validation_command = _verify_runtime_validation_command(
            image_spec=image_spec,
            image_id=image_id,
            runner=runner,
        )
        results.append(
            RuntimeImageBuildResult(
                role=image_spec.role,
                image_reference=image_reference,
                image_id=image_id,
                build_commit=initial_git_identity.commit,
                build_time=initial_git_identity.commit_time,
                recipe_digest=recipe_digest,
                runtime_user=image_spec.runtime_user,
                working_directory=image_spec.runtime_working_directory,
                validation_command=validation_command,
                verified_modules=verified_modules,
            )
        )
    final_git_identity = clean_source_git_identity(release_root, runner)
    if final_git_identity != initial_git_identity:
        raise control_error(
            "SOURCE_TREE_DRIFT",
            "source-root",
            "源码提交身份在真实镜像构建期间发生变化",
            "丢弃本轮镜像并从同一干净提交重新构建",
        )
    return tuple(results)


def _operations_base_args() -> list[str]:
    """生成 operations 临时容器的最小权限命令前缀。

    返回:
        list[str]: 禁网、只读、清空 capability 且启用 no-new-privileges 的 Docker 参数。
    """

    return [
        "docker",
        "create",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=16m",
    ]


def _initialize_runtime_volume_layout(
    *,
    release_root: Path,
    instance_root: Path,
    operations_image: str,
    runner: CommandRunner,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> None:
    """通过唯一受限 operations 命令初始化一个登记实例根。

    参数:
        release_root（Path）表示提供当前 operations 模块的已验证 release 根。
        instance_root（Path）表示待初始化的登记实例根。
        operations_image（str）表示候选计划冻结的 operations 镜像引用。
        runner（CommandRunner）表示执行无网络、去权容器命令的边界。
        temporary_owner（TemporaryContainerOwner | None）表示当前事务的临时容器登记与恢复边界。
    """

    arguments = _operations_base_args()
    arguments.extend(
        (
            "--cap-add",
            "CHOWN",
            "--cap-add",
            "DAC_OVERRIDE",
            "--cap-add",
            "FOWNER",
            "--mount",
            (
                f"type=bind,src={release_root},"
                f"dst={DEPLOYMENT_CONTAINER_FILESYSTEM.operations_release_root},readonly"
            ),
            "--mount",
            (f"type=bind,src={instance_root}," f"dst={DEPLOYMENT_CONTAINER_FILESYSTEM.operations_instance_root}"),
            operations_image,
            *_authorized_runtime_module_args(
                release_root,
                "operations",
                "scripts.operations.runtime.volume_layout",
            ),
            "--source-root",
            str(DEPLOYMENT_CONTAINER_FILESYSTEM.operations_release_root),
            "--instance-root",
            str(DEPLOYMENT_CONTAINER_FILESYSTEM.operations_instance_root),
            "--apply",
            "--confirm",
            "INITIALIZE_RUNTIME_VOLUMES",
        )
    )
    run_temporary_container(
        tuple(arguments),
        runner=runner,
        owner=temporary_owner,
        execution_policy=CommandExecutionPolicy(DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS),
    )


def _initialize_candidate_storage(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> None:
    """以受限 operations 容器初始化候选实例目录布局。

    参数:
        context（DeploymentPlanContext）表示候选实例根、release 根和 operations 镜像。
        runner（CommandRunner）表示执行单次卷布局初始化命令的边界。
        temporary_owner（TemporaryContainerOwner | None）表示当前候选 journal 的临时容器所有者。

    异常:
        DeploymentControlError: 目录初始化或受限容器命令失败时抛出。
    """

    ensure_private_directory_chain(
        context.candidate_root,
        context.candidate_instance_root,
    )
    _initialize_runtime_volume_layout(
        release_root=context.release_root,
        instance_root=context.candidate_instance_root,
        operations_image=_plan_image_name(context.plan, "operations"),
        runner=runner,
        temporary_owner=temporary_owner,
    )
    _ensure_application_postgres_initialized(
        context.candidate_instance_root,
        runner,
        expected_instance=context.plan["candidate"]["instance_ref"],
        expected_generation=context.plan["candidate"]["generation_ref"],
    )


def _initialize_production_storage_control(
    *,
    release_root: Path,
    instance_root: Path,
    operations_image: str,
    runner: CommandRunner,
    temporary_owner: TemporaryContainerOwner | None = None,
    expected_instance: str | None = None,
    expected_generation: str | None = None,
) -> None:
    """在停服前幂等补齐正式实例的锁文件与权限合同。

    参数:
        release_root（Path）表示提供运行目录初始化模块的当前候选 release 根。
        instance_root（Path）表示现网稳定实例根，操作仅补齐登记控制文件。
        operations_image（str）表示已经验证身份的候选 operations 镜像引用。
        runner（CommandRunner）表示执行最小权限初始化容器的命令边界。
        temporary_owner（TemporaryContainerOwner | None）表示当前发布 journal 的临时容器所有者。
    """

    _initialize_runtime_volume_layout(
        release_root=release_root,
        instance_root=instance_root,
        operations_image=operations_image,
        runner=runner,
        temporary_owner=temporary_owner,
    )

    _ensure_application_postgres_initialized(
        instance_root, runner, expected_instance=expected_instance, expected_generation=expected_generation
    )


def _secret_parent_from_environment(
    environment: Mapping[str, str],
) -> Path:
    """从中央 Secret 绑定投影唯一共同宿主父目录。

    参数:
        environment（Mapping[str, str]）表示由 Profile 与绑定契约生成的完整 resolved env。

    返回:
        Path: 共享 Secret 文件共同且唯一的直接父目录；实例存储 Secret 由实例根只读挂载。

    异常:
        DeploymentControlError: 任一绑定路径缺失，或登记文件没有收口到同一父目录时抛出。
    """

    host_files: list[Path] = []
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        if binding.instance_owned:
            continue
        value = environment.get(binding.host_environment_name)
        if not isinstance(value, str) or not value:
            raise control_error(
                "SECRET_BINDING_INCOMPLETE",
                binding.host_environment_name,
                "resolved env 缺少登记的宿主 Secret 路径",
                "从 DeploymentSecretBinding 重新生成完整环境",
            )
        host_files.append(Path(value))
    parents = {path.parent for path in host_files}
    if len(parents) != 1:
        raise control_error(
            "SECRET_BINDING_INCOMPLETE",
            "secret root",
            "resolved env 的宿主 Secret 路径未折叠到唯一绑定根",
            "从 DeploymentSecretBinding 重新生成完整环境",
        )
    return next(iter(parents))


def _run_operations_configuration_preflight(
    *,
    plan: Mapping[str, Any],
    release_root: Path,
    resolved_environment: Path,
    rendered_compose: Path,
    instance_root: Path,
    storage_generation_ref: str,
    environment: Mapping[str, str],
    runner: CommandRunner,
    candidate_subnet: ipaddress.IPv4Network | None,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> None:
    """用登记 operations 镜像校验一套正式或候选 Compose 运行配置。

    参数:
        plan（Mapping[str, Any]）表示提供 release、镜像和构建身份的冻结计划。
        release_root（Path）表示只读挂载给 operations 的受控 release 根。
        resolved_environment（Path）表示本次运行模式生成并待校验的完整环境文件。
        rendered_compose（Path）表示接收 operations 输出的规范 Compose JSON 证据文件。
        instance_root（Path）表示只读提供当前模式存储布局的实例根。
        storage_generation_ref（str）表示本次配置必须绑定的逻辑存储代次。
        environment（Mapping[str, str]）表示用于派生 Secret 根和输入摘要的完整环境。
        runner（CommandRunner）表示执行受限、禁网 operations 容器并按完整 ID 确认清理的命令边界。
        candidate_subnet（ipaddress.IPv4Network | None）表示候选模式冻结子网；正式模式为空。
        temporary_owner（TemporaryContainerOwner | None）表示当前事务的临时容器登记与恢复边界。

    异常:
        DeploymentControlError: 计划身份、Secret 绑定或 operations 配置验收不闭合时抛出。
    """

    source = plan.get("source")
    build = plan.get("build")
    inputs = plan.get("inputs")
    if (not isinstance(source, dict) or not isinstance(build, dict)
            or not isinstance(inputs, Mapping)
            or not {"instance_binding_digest", "knowledge_query_binding_digest"} <= inputs.keys()):
        raise control_error(
            "PLAN_IMAGE_IDENTITY_INVALID",
            "operations preflight",
            "plan 缺少 operations 预检所需构建身份或绑定摘要",
            "使用未修改的登记 plan",
        )
    secret_parent = _secret_parent_from_environment(environment)
    arguments = _operations_base_args()
    arguments.extend(
        (
            "--cap-add",
            "DAC_READ_SEARCH",
            "--mount",
            f"type=bind,src={release_root},dst={release_root},readonly",
            "--mount",
            f"type=bind,src={instance_root},dst={instance_root},readonly",
            "--mount",
            f"type=bind,src={secret_parent},dst={secret_parent},readonly",
            "--mount",
            (
                f"type=bind,src={rendered_compose},"
                f"dst={DEPLOYMENT_CONTAINER_FILESYSTEM.rendered_compose_path},readonly"
            ),
            _plan_image_name(plan, "operations"),
            *_authorized_runtime_module_args(
                release_root,
                "operations",
                "scripts.operations.runtime.config_preflight",
            ),
            "--env-file",
            str(resolved_environment),
            "--application-root",
            str(release_root),
            "--compose-config-json",
            str(DEPLOYMENT_CONTAINER_FILESYSTEM.rendered_compose_path),
            "--instance-root",
            str(instance_root),
            "--compose-build-commit",
            str(source.get("commit")),
            "--compose-build-time",
            str(build.get("build_time")),
            "--compose-build-recipe-digest",
            str(build.get("recipe_digest")),
            "--compose-image-tag",
            str(build.get("image_tag")),
            "--storage-generation-ref",
            storage_generation_ref,
            "--instance-binding",
            str(DeploymentReleaseLayout(release_root).instance_binding),
            "--instance-binding-sha256",
            str(inputs["instance_binding_digest"]),
            "--knowledge-query-binding",
            str(DeploymentReleaseLayout(release_root).knowledge_query_binding),
            "--knowledge-query-binding-sha256",
            str(inputs["knowledge_query_binding_digest"]),
        )
    )
    if candidate_subnet is not None:
        arguments.extend(
            (
                "--candidate-subnet",
                str(candidate_subnet),
            )
        )
    run_temporary_container(
        tuple(arguments),
        runner=runner,
        owner=temporary_owner,
        execution_policy=CommandExecutionPolicy(DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS),
    )


def _render_and_preflight(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> str:
    """渲染 Compose 并在构建 gateway 前完成候选 operations 预检。

    参数:
        context（DeploymentPlanContext）表示 release、候选根、完整 env 和冻结身份。
        runner（CommandRunner）表示执行 Compose config 与受限 operations 容器的边界。
        temporary_owner（TemporaryContainerOwner | None）表示当前候选 journal 的临时容器所有者。

    返回:
        str: 通过配置、Compose、存储和 Schema 预检的渲染 JSON 摘要。

    异常:
        DeploymentControlError: Compose 渲染或任一完整预检失败时抛出。
    """

    # 存储阶段已闭合其生成文件，此时连同宿主前置材料统一核完整文件合同，早于启动候选应用。
    host_file_contract_preflight(context.candidate_environment)
    rendered = runner.run(_compose_args(context, "config", "--format", "json")).stdout.encode("utf-8")
    compose_path = context.candidate_layout.rendered_compose
    atomic_write(compose_path, rendered, mode=0o600)
    _run_operations_configuration_preflight(
        plan=context.plan,
        release_root=context.release_root,
        resolved_environment=context.release_layout.resolved_environment,
        rendered_compose=compose_path,
        instance_root=context.candidate_instance_root,
        storage_generation_ref=str(
            context.plan["candidate"]["generation_ref"],
        ),
        environment=context.candidate_environment,
        runner=runner,
        candidate_subnet=context.candidate_topology.network_subnet,
        temporary_owner=temporary_owner,
    )
    return sha256_bytes(rendered)


def _verify_registered_images(
    plan: Mapping[str, Any],
    run: Mapping[str, Any],
    runner: CommandRunner,
) -> Mapping[str, str]:
    """正式发布及恢复入口复核 candidate 冻结的全部镜像引用、标签和 image ID。

    参数:
        plan（Mapping[str, Any]）表示冻结镜像名称与 OCI 标签输入的计划。
        run（Mapping[str, Any]）表示 candidate 保存的精确镜像 ID journal。
        runner（CommandRunner）表示执行 Docker image inspect 的命令边界。

    返回:
        Mapping[str, str]: 按中央镜像职责索引的当前已验证 image ID。

    异常:
        DeploymentControlError: 引用闭集、标签、构建族根绑定或 image ID 漂移时抛出。
    """

    build = plan.get("build")
    plan_images = build.get("images") if isinstance(build, dict) else None
    image_tag = build.get("image_tag") if isinstance(build, dict) else None
    run_images = run.get("image_ids")
    specs = deployment_image_specs_by_role()
    if (
        not isinstance(plan_images, dict)
        or not isinstance(image_tag, str)
        or not isinstance(run_images, dict)
        or set(plan_images) != set(specs)
        or set(run_images) != set(specs)
    ):
        raise control_error(
            "CANDIDATE_IMAGE_EVIDENCE_INVALID",
            "deployment run",
            "候选镜像引用或 ID 闭集不完整",
            "核对原 plan 的镜像引用与候选验收冻结的规范内容 ID",
        )
    registered_image_ids: dict[str, str] = {}
    for role in specs:
        registered_image_id = run_images.get(role)
        if not isinstance(registered_image_id, str) or DOCKER_IMAGE_ID_PATTERN.fullmatch(registered_image_id) is None:
            raise control_error(
                "CANDIDATE_IMAGE_EVIDENCE_INVALID",
                role,
                "候选镜像 ID 必须是规范 Docker 内容 ID",
                "核对原 plan 的镜像引用与候选验收冻结的规范内容 ID",
            )
        registered_image_ids[role] = registered_image_id
    verified: dict[str, str] = {}
    for spec in specs.values():
        expected_image = f"{spec.repository}:{image_tag}"
        registered_image = plan_images.get(spec.role)
        build_family_root_image_id: str | None = None
        if spec.build_family_root_role is not None:
            build_family_root_image_id = registered_image_ids[spec.build_family_root_role]
        if registered_image != expected_image:
            raise control_error(
                "CANDIDATE_IMAGE_EVIDENCE_INVALID",
                spec.role,
                "plan 镜像引用与唯一镜像目录不一致",
                "核对原 plan 的镜像目录、仓库与唯一 tag 映射",
            )
        image_id = inspect_image_identity(
            runner,
            image=expected_image,
            role=spec.role,
            expected_labels=_expected_image_labels(
                plan,
                spec.role,
                build_family_root_image_id=build_family_root_image_id,
            ),
            allow_absent=False,
        )
        if registered_image_ids[spec.role] != image_id:
            raise control_error(
                "CANDIDATE_IMAGE_EVIDENCE_DRIFT",
                spec.role,
                "candidate 验收后的镜像 ID 已变化",
                "核对原 plan 的镜像引用与候选验收冻结的规范内容 ID",
            )
        verified[spec.role] = image_id
    return verified
