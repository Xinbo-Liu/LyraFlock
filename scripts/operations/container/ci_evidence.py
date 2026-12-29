"""构建真实角色镜像，并校验 image inspect 身份与 operations 离线边界。

``verify-operations-image`` 入口只读取调用方采集的 inspect JSON；显式 CI 使用
``verify-runtime-images`` 委托部署控制面唯一公开构建 API。两条入口复用同一严格 JSON decoder 和
operations 配置校验，不生成二次证据清单，也不在本模块维护 Dockerfile、角色或构建命令副本。
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

from agent_contracts.deployment.container import (
    DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL,
    DEPLOYMENT_IMAGE_BUILD_TIME_LABEL,
    DEPLOYMENT_IMAGE_ROLE_LABEL,
    DeploymentContainerRuntimeSpec,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.release import DEPLOYMENT_IDENTITY_POLICY
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from app.settings.config import (
    ConfigComposeManagedValueKind,
    runtime_compose_managed_environment_value_kinds,
    runtime_environment_names,
)
from deploy.control_plane.build import RuntimeImageBuildResult, build_and_validate_runtime_images
from deploy.control_plane.contracts import DeploymentControlError
from deploy.control_plane.local_io import SubprocessCommandRunner
from deploy.control_plane.planning import deployment_host_control_environment, load_release_runtime_policy
from scripts.common.repository_layout import REPOSITORY_ROOT

_SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"^sha256:[0-9a-f]{64}$")
_FULL_GIT_SHA_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")


class ContainerImageInspectionError(ValueError):
    """表示镜像 inspect 事实不符合容器身份或离线运行合同。"""


@dataclass(frozen=True, slots=True)
class ContainerImageIdentity:
    """保存一项经过运行时校验的容器镜像身份。

    字段:
        image_id（str）表示 Docker 本地 ``sha256:`` 内容 ID。
        build_commit（str）表示 OCI revision 中的完整 40 位源码提交。
        build_time（str）表示 OCI created 中带显式时区的构建时间。
    """

    image_id: str
    build_commit: str
    build_time: str


def _offline_image_runtime_contract() -> tuple[str, DeploymentContainerRuntimeSpec]:
    """读取唯一非服务镜像及其最小运行身份。

    返回:
        tuple[str, DeploymentContainerRuntimeSpec]: 镜像职责和中央容器运行合同。

    异常:
        RuntimeError: 镜像目录没有且只有一个非服务运行身份时抛出。
    """

    offline_specs = tuple(spec for spec in deployment_image_specs_by_role().values() if not spec.compose_service)
    if len(offline_specs) != 1 or offline_specs[0].container_runtime is None:
        raise RuntimeError("部署镜像目录必须登记唯一离线 operations 运行身份")
    return offline_specs[0].role, offline_specs[0].container_runtime


def parse_container_image_inspection(raw_inspection: object) -> ContainerImageIdentity:
    """把单个不可信 Docker image inspect 值收窄为不可变镜像身份。

    参数:
        raw_inspection（object）表示一个精确镜像引用对应的原始 inspect JSON。

    返回:
        ContainerImageIdentity: 只保留内容 ID、OCI revision 和 OCI created 的不可变身份。

    异常:
        ContainerImageInspectionError: inspect 不是单项数组、内容 ID 不是 SHA-256，或者 OCI revision
            与 created 标签缺失、类型非法或不符合构建时间合同时抛出。
    """

    if not isinstance(raw_inspection, list) or len(raw_inspection) != 1:
        raise ContainerImageInspectionError("image inspect 必须恰有一项")
    inspection = raw_inspection[0]
    if not isinstance(inspection, Mapping):
        raise ContainerImageInspectionError("image inspect 项必须是 object")

    image_id = inspection.get("Id")
    if not isinstance(image_id, str) or _SHA256_PATTERN.fullmatch(image_id) is None:
        raise ContainerImageInspectionError("image inspect 缺少合法 SHA-256 image ID")
    config = inspection.get("Config")
    if not isinstance(config, Mapping):
        raise ContainerImageInspectionError("image inspect 缺少 Config object")
    labels = config.get("Labels")
    if not isinstance(labels, Mapping):
        raise ContainerImageInspectionError("image inspect 缺少 Labels object")
    build_commit = labels.get(DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL)
    build_time = labels.get(DEPLOYMENT_IMAGE_BUILD_TIME_LABEL)
    if not isinstance(build_commit, str) or _FULL_GIT_SHA_PATTERN.fullmatch(build_commit) is None:
        raise ContainerImageInspectionError("image inspect 缺少完整 OCI revision 提交")
    if not isinstance(build_time, str):
        raise ContainerImageInspectionError("image inspect 缺少 OCI created 构建时间")
    _require_timezone_aware_timestamp(build_time, "image inspect 的 OCI created")
    return ContainerImageIdentity(
        image_id=image_id,
        build_commit=build_commit,
        build_time=build_time,
    )


def validate_operations_image_inspection(
    raw_inspection: object,
    *,
    expected_commit: str,
    expected_build_time: str,
    expected_image_id: str | None = None,
) -> None:
    """验证 operations 镜像的 OCI 身份和最小运维配置。

    参数:
        raw_inspection（object）表示 ``docker image inspect`` 的严格 JSON 值。
        expected_commit（str）表示候选源码的完整 40 位提交身份。
        expected_build_time（str）表示带显式时区的冻结 OCI 构建时间。
        expected_image_id（str | None）表示调用方按内容 ID 查询时必须返回的同一镜像；inspect 文件
            入口不提供该值。

    异常:
        ContainerImageInspectionError: 预期身份非法，镜像身份与候选不一致，或者镜像角色、环境、用户、
            工作目录、入口及常驻服务元数据不符合精确合同时抛出。

    安全:
        本函数不执行镜像。operations 容器在 Compose 外以只读 rootfs 和最小 capability 临时运行；
        网络由具体操作显式指定，TLS 边缘探针共享已登记 gateway 的网络命名空间。
    """

    if _FULL_GIT_SHA_PATTERN.fullmatch(expected_commit) is None:
        raise ContainerImageInspectionError("预期 operations 镜像提交必须是完整 40 位 SHA")
    _require_timezone_aware_timestamp(expected_build_time, "预期 operations 镜像构建时间")
    identity = parse_container_image_inspection(raw_inspection)
    if (
        identity.build_commit != expected_commit
        or identity.build_time != expected_build_time
        or (
            expected_image_id is not None
            and (
                _SHA256_PATTERN.fullmatch(expected_image_id) is None
                or identity.image_id != expected_image_id
            )
        )
    ):
        raise ContainerImageInspectionError("operations 镜像 OCI 身份与候选快照不一致")

    if not isinstance(raw_inspection, list) or len(raw_inspection) != 1:
        raise ContainerImageInspectionError("operations image inspect 必须恰有一项")
    inspection = raw_inspection[0]
    if not isinstance(inspection, Mapping):
        raise ContainerImageInspectionError("operations image inspect 项必须是 object")
    config = inspection.get("Config")
    if not isinstance(config, Mapping):
        raise ContainerImageInspectionError("operations image inspect 缺少 Config object")
    image_role, runtime_contract = _offline_image_runtime_contract()
    labels = config.get("Labels")
    if not isinstance(labels, Mapping) or labels.get(DEPLOYMENT_IMAGE_ROLE_LABEL) != image_role:
        raise ContainerImageInspectionError("operations 镜像角色标签缺失")
    if config.get("ExposedPorts") not in (None, {}):
        raise ContainerImageInspectionError("operations 镜像不得声明暴露端口")
    if config.get("Healthcheck") is not None:
        raise ContainerImageInspectionError("operations 镜像不得声明 healthcheck")
    if config.get("Volumes") not in (None, {}):
        raise ContainerImageInspectionError("operations 镜像不得声明 volume")
    if config.get("StopSignal") not in (None, ""):
        raise ContainerImageInspectionError("operations 镜像不得声明常驻服务 stop signal")
    if config.get("User") != runtime_contract.user or config.get("WorkingDir") != runtime_contract.working_directory:
        raise ContainerImageInspectionError("operations 镜像 root 身份或工作目录漂移")
    if config.get("Entrypoint") != list(runtime_contract.entrypoint) or config.get("Cmd") != list(
        runtime_contract.command
    ):
        raise ContainerImageInspectionError("operations 镜像入口或默认命令漂移")

    managed_environment_kinds = runtime_compose_managed_environment_value_kinds()
    environments_by_kind = {kind: name for name, kind in managed_environment_kinds.items()}
    expected_environment = {
        *runtime_contract.static_environment,
        f"PATH={runtime_contract.path_environment}",
        f"{environments_by_kind[ConfigComposeManagedValueKind.BUILD_COMMIT]}={expected_commit}",
        f"{environments_by_kind[ConfigComposeManagedValueKind.BUILD_TIME]}={expected_build_time}",
    }
    raw_environment = config.get("Env")
    actual_environment = _container_environment_mapping(raw_environment)
    expected_environment_mapping = _container_environment_mapping(
        list(expected_environment)
    )
    if any(
        actual_environment.get(name) != value
        for name, value in expected_environment_mapping.items()
    ) or (
        set(actual_environment) & runtime_environment_names()
    ) != (set(expected_environment_mapping) & runtime_environment_names()):
        raise ContainerImageInspectionError("operations 镜像环境不符合最小运维闭集")


def _container_environment_mapping(raw_environment: object) -> dict[str, str]:
    """把 Docker Config.Env 收窄为环境键唯一的映射。

    基础镜像在自身 Config 中登记的工具链环境会被 Docker 继承，因此这里不复制其名称列表。当前仓库
    能增加的 ``ENV`` 由 Dockerfile 静态合同精确闭合；本入口只要求中央 operations 合同值精确相等，
    并拒绝额外项目运行配置键，避免把服务配置带入运维镜像。

    参数:
        raw_environment（object）表示尚未信任的 Docker ``Config.Env`` 值。

    返回:
        dict[str, str]: 环境键唯一且保留原始值的映射。

    异常:
        ContainerImageInspectionError: 根值不是字符串数组，或条目缺少键、等号或键唯一性时抛出。
    """

    if not isinstance(raw_environment, list) or not all(
        isinstance(item, str) for item in raw_environment
    ):
        raise ContainerImageInspectionError("operations 镜像 Env 必须是字符串数组")
    result: dict[str, str] = {}
    for item in raw_environment:
        name, separator, value = item.partition("=")
        if not separator or not name or name in result:
            raise ContainerImageInspectionError("operations 镜像 Env 包含非法或重复环境键")
        result[name] = value
    return result


def _runtime_image_results_by_role(
    results: Sequence[RuntimeImageBuildResult],
) -> dict[str, RuntimeImageBuildResult]:
    """按中央角色目录闭合公开构建 API 返回的真实镜像结果。

    参数:
        results（Sequence[RuntimeImageBuildResult]）表示构建模块公开 API 返回的本轮真实构建结果。

    返回:
        dict[str, RuntimeImageBuildResult]: 角色唯一、角色全集相等且共享候选身份的结果映射。

    异常:
        ContainerImageInspectionError: 结果出现重复/缺失角色、内容 ID 复用或候选身份漂移时抛出。
    """

    expected_roles = {
        role
        for role, spec in deployment_image_specs_by_role().items()
        if spec.runtime_module_contract is not None
    }
    results_by_role: dict[str, RuntimeImageBuildResult] = {}
    for result in results:
        if result.role in results_by_role:
            raise ContainerImageInspectionError("真实角色镜像构建结果包含重复角色")
        results_by_role[result.role] = result
    if set(results_by_role) != expected_roles:
        raise ContainerImageInspectionError("真实角色镜像构建结果未闭合中央角色目录")
    common_identities = {
        (result.build_commit, result.build_time, result.recipe_digest)
        for result in results_by_role.values()
    }
    if len(common_identities) != 1 or len(
        {result.image_id for result in results_by_role.values()}
    ) != len(results_by_role):
        raise ContainerImageInspectionError("真实角色镜像没有形成唯一同源候选身份")
    return results_by_role


def _verify_runtime_images(*, evidence_root: Path, builder_name: str, asset_root: Path | None) -> None:
    """通过构建模块公开 API 构建全部登记角色，并复核唯一离线镜像配置。

    参数:
        evidence_root（Path）表示由公开构建 API 原子创建的仓库外本轮证据根。
        builder_name（str）表示本轮独占且由部署控制面校验的 Buildx builder 名称。
        asset_root（Path | None）表示只传给宿主构建器的资产根覆盖。

    异常:
        DeploymentControlError: 策略、宿主执行或真实构建验收失败时抛出。
        ContainerImageInspectionError: 角色结果或离线镜像 inspect 未形成闭集时抛出。

    副作用:
        通过最小宿主环境调用 Docker；证据目录内容只由部署构建 API 管理，本模块不写摘要文件。
    """

    policy = load_release_runtime_policy(REPOSITORY_ROOT)
    runner = SubprocessCommandRunner(
        control_environment=deployment_host_control_environment(policy),
    )
    try:
        results_by_role = _runtime_image_results_by_role(
            build_and_validate_runtime_images(
                release_root=REPOSITORY_ROOT,
                evidence_root=evidence_root,
                builder_name=builder_name,
                runner=runner,
                asset_root=asset_root,
            )
        )
        offline_role, _runtime_contract = _offline_image_runtime_contract()
        offline_result = results_by_role[offline_role]
        inspection = runner.run(("docker", "image", "inspect", offline_result.image_id))
        validate_operations_image_inspection(
            _load_json_text(inspection.stdout),
            expected_commit=offline_result.build_commit,
            expected_build_time=offline_result.build_time,
            expected_image_id=offline_result.image_id,
        )
    except KeyError as exc:
        raise ContainerImageInspectionError("真实角色镜像缺少唯一离线运行身份") from exc
    except DeploymentControlError as exc:
        evidence = runner.last_failure_evidence
        if evidence is None:
            raise
        metadata = f"外部命令状态码 {evidence.exit_code}"
        if evidence.timeout_kind is not None:
            metadata += f"，超时类型 {evidence.timeout_kind}"
        if evidence.truncated:
            metadata += "，输出证据不完整"
        detail = "\n".join(evidence.summary)
        suffix = f"\n{detail}" if detail else ""
        raise RuntimeError(f"{exc}；{metadata}{suffix}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    """执行 inspect JSON 校验或显式真实角色镜像 CI 验收。

    参数:
        argv（Sequence[str] | None）表示可选命令行参数；``None`` 时读取当前进程参数。

    返回:
        int: 所选入口的镜像身份与运行边界全部通过时返回 0；输入或合同失败时由 argparse 退出。

    副作用:
        inspect JSON 入口只读指定文件；真实镜像入口经最小环境 runner 调用部署构建 API 与 Docker。
        本模块不写证据清单、不读取 Secret，构建临时内容只由公开 API 写入指定 EvidenceRoot。
    """

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "verify-operations-image":
            validate_operations_image_inspection(
                _load_json(args.inspect_json),
                expected_commit=str(args.expected_commit),
                expected_build_time=str(args.expected_build_time),
            )
            return 0
        if args.command == "verify-runtime-images":
            _verify_runtime_images(
                evidence_root=args.evidence_root,
                builder_name=str(args.builder_name),
                asset_root=args.asset_root,
            )
            return 0
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    return _unreachable_command(args.command)


def _build_parser() -> argparse.ArgumentParser:
    """构造 inspect JSON 入口与真实角色镜像 CI 入口。

    返回:
        argparse.ArgumentParser: 精确登记 inspect 参数与真实构建 EvidenceRoot/builder 参数的解析器。
    """

    parser = argparse.ArgumentParser(description="验收真实角色镜像及 operations 离线运行配置")
    subparsers = parser.add_subparsers(dest="command", required=True)
    operations_image = subparsers.add_parser(
        "verify-operations-image",
        description="验证 operations 镜像没有携带 backend 常驻服务元数据",
    )
    operations_image.add_argument("--inspect-json", type=Path, required=True)
    operations_image.add_argument("--expected-commit", required=True)
    operations_image.add_argument("--expected-build-time", required=True)
    runtime_images = subparsers.add_parser(
        "verify-runtime-images",
        description="通过部署控制面唯一构建 API 验收全部登记角色镜像",
    )
    runtime_images.add_argument("--evidence-root", type=Path, required=True)
    runtime_images.add_argument("--builder-name", required=True)
    runtime_images.add_argument("--asset-root", type=Path)
    return parser


def _require_timezone_aware_timestamp(value: str, label: str) -> None:
    """按发布身份合同核验构建时间，失败时保留调用方的字段标签。"""

    try:
        DEPLOYMENT_IDENTITY_POLICY.build_time(value)
    except ValueError as exc:
        raise ContainerImageInspectionError(f"{label} 不是带显式时区的规范构建时间") from exc


def _load_json(path: str | Path) -> object:
    """读取严格 UTF-8 JSON，拒绝重复键、非有限数值和解析容量溢出。

    参数:
        path（str | Path）表示 Docker inspect JSON 文件路径。

    返回:
        object: 已解析且仍待业务结构校验的 JSON 根值。

    异常:
        OSError: 文件无法读取时抛出。
        UnicodeError: 文件不是合法 UTF-8 时抛出。
        ContainerImageInspectionError: JSON 语法、重复键、数值或解析容量不符合严格合同时抛出。
    """

    return _load_json_text(Path(path).read_text(encoding="utf-8"))


def _load_json_text(text: str) -> object:
    """文件与 Docker stdout 共用严格解析，并把失败转换为镜像检查异常。"""

    try:
        return loads_strict_json(text)
    except StrictJsonError as exc:
        raise ContainerImageInspectionError("image inspect 不是严格 JSON") from exc


def _unreachable_command(command: object) -> NoReturn:
    """拒绝 argparse 已声明闭集之外的不可达子命令。

    参数:
        command（object）表示没有被当前分派分支消费的解析值。

    返回:
        NoReturn: 本函数始终抛出 ``RuntimeError``，不会正常返回。
    """

    raise RuntimeError(f"容器镜像校验命令分派到不可达分支: {command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
