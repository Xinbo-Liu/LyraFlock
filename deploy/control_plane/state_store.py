"""部署计划、运行日志、索引、发布快照与恢复状态的持久化边界。"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from agent_contracts.deployment.knowledge_query import (
    KNOWLEDGE_QUERY_SECRET_NAMES,
    knowledge_query_generated_files,
    validate_knowledge_query_binding,
)
from agent_contracts.deployment.layout import (
    DeploymentLayout,
    DeploymentReleaseLayout,
)
from agent_contracts.deployment.package import (
    DEPLOYMENT_PACKAGE_DESCRIPTION,
    DeploymentPackage,
    PackageFile,
    decode_deployment_package,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_RELEASE_INPUT_SPECS,
    DeploymentReleaseInputSpec,
    deployment_file_tree_digest,
)
from agent_contracts.deployment.runtime_layout import (
    RUNTIME_GID,
    RUNTIME_UID,
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.generation import (
    StoragePhase,
)
from agent_contracts.foundation.enumeration import parse_str_enum
from deploy.control_plane.attempts import (
    utc_now,
)
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    RUN_SCHEMA,
    SUPPORTED_PLAN_SCHEMAS,
    DeploymentPlanContext,
    DeploymentRunStatus,
    RegisteredCandidateNetwork,
    _InstallPlanHistoryEntry,
    _InstallPlanHistorySnapshot,
    _InstallStorageRecoveryPhase,
    _PlanOperationsContract,
    plan_package_input,
    plan_snapshot_digest,
)
from deploy.control_plane.diagnostics import (
    control_error,
    diagnostic_locations,
)
from deploy.control_plane.instance import instance_materials
from deploy.control_plane.local_io import (
    PLAN_ID_HEX_LENGTH,
    PLAN_ID_PATTERN,
    SHA256_HEX_PATTERN,
    atomic_write,
    ensure_private_directory_chain,
    file_state_digest,
    load_json_file,
    parse_env_file,
    path_entry_exists,
    read_entire_stable_file,
    render_env,
    safe_remove_tree,
    sha256_bytes,
    validate_source_parent_chain,
)
from deploy.control_plane.phase_journal import PROMOTION_FIELDS
from deploy.host_file_security import (
    canonical_directory_metadata as _canonical_directory_metadata,
)
from deploy.host_file_security import (
    is_root_exclusive_entry as _is_root_exclusive_entry,
)
from deploy.host_file_security import read_storage_generation_state_projection
from deploy.json_contract import canonical_json_bytes
from deploy.temporary_container import pending_temporary_container_id
from host_filesystem.durability import fsync_directory as _fsync_directory
from scripts.common.deployment_package import (
    description_bytes,
    package_file_identity,
    package_snapshot_digest,
    package_snapshot_files,
)
from scripts.common.stable_file_input import StableFileInputError
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
    EdgeSecurityError,
    resolve_release_pointer,
)

INDEX_SCHEMA: Final[str] = "lyraflockDeploymentIndex/v2"
RELEASE_SNAPSHOT_SCHEMA: Final[str] = "lyraflockDeploymentReleaseSnapshot/v1"
_INSTALL_STORAGE_INTENT_SCHEMA: Final[str] = "lyraflockDeploymentInstallStorageIntent/v1"
INSTALL_STORAGE_BINDING_SCHEMA: Final[str] = "lyraflockDeploymentInstallStorageBinding/v1"
_INSTALL_PLAN_HISTORY_SCHEMA: Final[str] = "lyraflockDeploymentInstallPlanHistory/v1"
_INSTALL_RELEVANT_RUN_FIELDS: Final[tuple[str, ...]] = (
    "image_ids",
    "new_backend",
    "new_gateway",
    "temporary_container_id",
    *PROMOTION_FIELDS,
)
OBSERVATION_SECONDS: Final[int] = 900
OBSERVATION_CHECKPOINT_SECONDS: Final[tuple[int, ...]] = (300, 900)


_PLAN_OPERATIONS_CONTRACT: Final[_PlanOperationsContract] = _PlanOperationsContract(
    observation_duration_seconds=OBSERVATION_SECONDS,
    observation_checkpoint_seconds=OBSERVATION_CHECKPOINT_SECONDS,
)


def plan_operations_contract(
    plan: Mapping[str, Any],
) -> _PlanOperationsContract:
    """严格验证并恢复当前 plan 的安装观察闭集。

    参数:
        plan（Mapping[str, Any]）表示已经读取但尚未信任运维参数的当前 plan。

    返回:
        _PlanOperationsContract: 仅由 plan 字段恢复的不可变正式执行参数。

    异常:
        DeploymentControlError: 任一字段缺失、多余、类型错误或偏离当前固定合同时抛出。
    """

    observation = plan.get("observation")
    checkpoints = observation.get("checkpoints_seconds") if isinstance(observation, dict) else None
    if (
        not isinstance(observation, dict)
        or set(observation) != {"duration_seconds", "checkpoints_seconds"}
        or type(observation.get("duration_seconds")) is not int
        or observation.get("duration_seconds") != OBSERVATION_SECONDS
        or not isinstance(checkpoints, list)
        or any(type(item) is not int for item in checkpoints)
        or tuple(checkpoints) != OBSERVATION_CHECKPOINT_SECONDS
    ):
        raise control_error(
            "PLAN_OPERATIONS_CONTRACT_INVALID",
            "observation",
            "当前 plan 的 15 分钟观察期及 5/15 分钟检查点不符合正式执行合同",
            "不停止服务；使用当前控制面重新生成并验收 candidate plan",
        )
    return _PLAN_OPERATIONS_CONTRACT


def active_storage_binding(instance_root: Path) -> tuple[str, str] | None:
    """从共享持久状态真源读取当前活动 generation/instance 引用。

    参数:
        instance_root（Path）表示生产实例根。

    返回:
        tuple[str, str] | None: 当前 generation 与 instance 引用；状态或活动绑定缺失时为 ``None``。

    异常:
        DeploymentControlError: 状态文件、JSON 字段与版本、摘要或引用格式不合规时抛出。
    """

    try:
        projection = read_storage_generation_state_projection(instance_root)
    except (OSError, ValueError) as exc:
        raise control_error(
            "ACTIVE_STORAGE_STATE_INVALID",
            "active storage",
            "代次控制根、存储状态 JSON 格式或阶段不变量非法",
            "停止发布并运行 storage-generation status",
        ) from exc
    active = projection.active
    if active is None:
        return None
    return active.generation_ref, active.instance_ref


def install_storage_expected_binding(
    plan: Mapping[str, Any],
) -> tuple[str, str]:
    """从冻结 plan 返回首装正式存储的预期 generation/instance 身份。

    参数:
        plan（Mapping[str, Any]）表示已经登记且内容摘要有效的当前 plan。

    返回:
        tuple[str, str]: 由 plan seed 唯一派生的 generation 与 instance 引用。

    异常:
        DeploymentControlError: plan 缺少规范安全引用时抛出。
    """

    production = plan.get("production_storage")
    generation_ref = production.get("generation_ref") if isinstance(production, Mapping) else None
    instance_ref = production.get("instance_ref") if isinstance(production, Mapping) else None
    if (
        not isinstance(generation_ref, str)
        or _SAFE_REF_PATTERN.fullmatch(generation_ref) is None
        or not isinstance(instance_ref, str)
        or _SAFE_REF_PATTERN.fullmatch(instance_ref) is None
    ):
        raise control_error(
            "PLAN_STORAGE_IDENTITY_INVALID",
            "install storage",
            "首装 plan 缺少规范正式应用 PG 数据库引用",
            "使用当前控制面重新生成 plan",
        )
    return generation_ref, instance_ref


def install_storage_intent_document(
    plan: Mapping[str, Any],
) -> dict[str, object]:
    """构造首个正式存储写操作之前必须耐久保存的 owner intent。

    intent 同时绑定完整 plan 摘要和预期物理身份；仅有相同引用但 plan 不同的 journal 不能据此
    接管存储。``preserve_on_failure`` 固定为真，明确该记录永远不授权自动删除正式存储。
    """

    generation_ref, instance_ref = install_storage_expected_binding(plan)
    return {
        "schema": _INSTALL_STORAGE_INTENT_SCHEMA,
        "plan_sha256": sha256_bytes(canonical_json_bytes(plan)),
        "expected_generation_ref": generation_ref,
        "expected_instance_ref": instance_ref,
        "preserve_on_failure": True,
    }


def validated_install_storage_intent(
    plan: Mapping[str, Any],
    run: Mapping[str, Any],
) -> tuple[str, str] | None:
    """验证可选首装存储 owner intent，并返回其预期物理身份。

    参数:
        plan（Mapping[str, Any]）表示 intent 必须绑定的不可变部署计划。
        run（Mapping[str, Any]）表示可能已经进入首装正式存储阶段的 journal。

    返回:
        tuple[str, str] | None: intent 完整闭合时返回预期绑定；尚未进入存储 mutation 时返回空。

    异常:
        DeploymentControlError: 已存在 intent 的 Schema、字段闭集、plan 摘要或物理身份漂移时抛出。
    """

    value = run.get("install_storage_intent")
    if value is None:
        return None
    expected = install_storage_intent_document(plan)
    if not isinstance(value, Mapping) or dict(value) != expected:
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "install storage intent",
            "首装正式存储 owner intent 未与当前 plan 和预期应用 PG 数据库身份闭合",
            "保留全部正式存储并核对原始 plan/run journal",
        )
    return (
        str(expected["expected_generation_ref"]),
        str(expected["expected_instance_ref"]),
    )


def validated_install_storage_binding(
    run: Mapping[str, Any],
    *,
    expected_binding: tuple[str, str],
) -> tuple[str, str] | None:
    """验证可选首装 active binding 只声明 owner intent 冻结的物理身份。"""

    value = run.get("install_storage_binding")
    if value is None:
        return None
    expected = {
        "schema": INSTALL_STORAGE_BINDING_SCHEMA,
        "generation_ref": expected_binding[0],
        "instance_ref": expected_binding[1],
        "preserve_on_failure": True,
    }
    if not isinstance(value, Mapping) or dict(value) != expected:
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "install storage binding",
            "首装正式存储 active binding 未与 owner intent 的预期身份闭合",
            "保留全部正式存储并核对原始 plan/run journal",
        )
    return expected_binding


def install_storage_recovery_state(
    instance_root: Path,
    *,
    expected_binding: tuple[str, str],
) -> tuple[_InstallStorageRecoveryPhase, int]:
    """读取首装正式存储并收窄为可由同一 owner intent 幂等重放的状态。

    参数:
        instance_root（Path）表示 Profile 冻结的正式实例根。
        expected_binding（tuple[str, str]）表示 owner intent 冻结的 generation/instance 引用。

    返回:
        tuple[_InstallStorageRecoveryPhase, int]: 缺席、revision=0 的仅控制目录、同身份可续做准备或晋升、
        已激活阶段及其原 CAS revision；发布中状态仍须由原晋升命令核对数据库回执。

    异常:
        DeploymentControlError: 状态不可读、引用不是预期值，或出现首装不允许的恢复/清理阶段时抛出。
    """

    control_root = instance_root / STORAGE_GENERATION_CONTROL_PATH
    control_present = os.path.lexists(control_root)
    try:
        projection = read_storage_generation_state_projection(instance_root)
    except (OSError, ValueError) as exc:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install storage baseline",
            "首装正式存储状态无法安全解析为 owner intent 可恢复状态",
            "保留全部存储；从拥有它的原 journal 恢复或人工核清",
        ) from exc
    if not control_present:
        if (
            projection.revision != 0
            or projection.phase is not StoragePhase.EMPTY
            or any(
                binding is not None
                for binding in (
                    projection.prepared,
                    projection.active,
                    projection.preparation,
                )
            )
        ):
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                "install storage baseline",
                "首装正式存储控制目录缺失但状态投影不是空基线",
                "保留全部存储并核对正式实例根",
            )
        return _InstallStorageRecoveryPhase.ABSENT, 0
    if projection.phase is StoragePhase.EMPTY and projection.revision == 0:
        return _InstallStorageRecoveryPhase.CONTROL_ONLY, 0
    if projection.phase is StoragePhase.PREPARING and projection.preparation is not None:
        preparation = projection.preparation
        if (
            (preparation.generation_ref, preparation.instance_ref) == expected_binding
            and preparation.deployment_kind == "production"
            and projection.prepared is None and projection.active is None
        ):
            return _InstallStorageRecoveryPhase.PREPARING, projection.revision
    if projection.phase in {StoragePhase.PREPARED, StoragePhase.PUBLISHING} and projection.prepared is not None:
        prepared = projection.prepared
        if (
            (prepared.generation_ref, prepared.instance_ref) == expected_binding
            and prepared.source == "empty"
            and projection.active is None
        ):
            return _InstallStorageRecoveryPhase.PREPARED, projection.revision
    if projection.phase is StoragePhase.ACTIVE and projection.active is not None:
        active = projection.active
        if (
            (active.generation_ref, active.instance_ref) == expected_binding
            and active.source == "empty"
            and projection.prepared is None
        ):
            return _InstallStorageRecoveryPhase.ACTIVE, projection.revision
    raise control_error(
        "DEPLOYMENT_BASELINE_AMBIGUOUS",
        "install storage baseline",
        "首装正式存储不属于 owner intent 允许的 control-only、preparing、prepared、publishing 或 active 状态",
        "保留全部存储；从拥有它的原 journal 恢复或人工核清",
    )


def copy_package_payload(source_root: Path, destination: Path, package: DeploymentPackage) -> dict[str, str]:
    """同句柄复制固定包到调用方独占的空目录，准备与候选快照共用内容验证和耐久化边界。"""

    files: dict[str, str] = {}
    expected_members = {item.path: item for item in package.files}
    descriptor_path = DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix()
    expected_members[descriptor_path] = PackageFile(
        descriptor_path, package.description_digest, len(package.canonical_bytes()), False,
    )
    copied_parents: set[Path] = set()
    validated_source_directories: set[Path] = set()
    for relative in package_snapshot_files(package):
        source, target = source_root / relative, destination / relative
        ensure_private_directory_chain(destination, target.parent)
        try:
            validate_source_parent_chain(source_root, source, validated_source_directories)
            metadata = source.lstat()
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or not _is_root_exclusive_entry(metadata)):
                raise OSError
            with target.open("xb") as output:
                member = package_file_identity(source, relative, on_chunk=output.write)
                expected = expected_members[relative]
                if member != expected:
                    raise StableFileInputError("package_member_identity_changed")
                os.fchmod(output.fileno(), 0o755 if expected.executable else 0o644)
                output.flush()
                os.fsync(output.fileno())
            files[relative] = member.sha256
            copied_parents.add(target.parent)
        except (OSError, StableFileInputError) as exc:
            raise control_error(
                "SOURCE_TREE_DRIFT", relative, "确认后的包成员或父链不再满足固定快照合同",
                "保留原记录，恢复 root 独占的无链接包目录后继续",
            ) from exc
    if deployment_file_tree_digest(tuple(files.items())) != package_snapshot_digest(package):
        raise control_error(
            "SOURCE_TREE_DRIFT", "package-root", "复制内容未匹配固定包成员摘要",
            "不发布快照，恢复同一包描述对应的原件后继续",
        )
    for parent in sorted(copied_parents, reverse=True):
        _fsync_directory(parent)
    return files


def copy_release_snapshot(context: DeploymentPlanContext) -> None:
    """把计划验证过的源码或包成员复制为固定 release 快照。

    参数:
        context（DeploymentPlanContext）表示源码树身份、跟踪文件序列和目标 release 布局。

    异常:
        DeploymentControlError: 源对象、树摘要、目标清单或既有快照身份发生漂移时抛出。
    """

    release_root = context.release_root
    manifest_path = context.release_layout.snapshot_manifest
    if path_entry_exists(release_root):
        verify_release_snapshot(context)
        return
    staging = release_root.with_name(f".{release_root.name}.partial")
    if path_entry_exists(staging):
        safe_remove_tree(staging, context.deployment_layout.releases)
    ensure_private_directory_chain(
        context.deployment_layout.releases,
        staging,
    )
    files: dict[str, str] = {}
    package_input = plan_package_input(context.plan)
    validated_source_directories: set[Path] = set()
    try:
        if package_input is not None:
            try:
                package = decode_deployment_package(
                    description_bytes(context.source_root / DEPLOYMENT_PACKAGE_DESCRIPTION),
                )
                if package.description_digest != package_input["description_sha256"]:
                    raise ValueError("package_description_changed")
            except (OSError, ValueError) as exc:
                raise control_error(
                    "SOURCE_TREE_DRIFT", "package-root", "包描述在确认后发生变化", "恢复原包后继续",
                ) from exc
            files = copy_package_payload(context.source_root, staging, package)
        for relative_text in context.tracked_files if package_input is None else ():
            source = context.source_root / relative_text
            target = staging / relative_text
            ensure_private_directory_chain(staging, target.parent)
            try:
                validate_source_parent_chain(
                    context.source_root,
                    source,
                    validated_source_directories,
                )
                source_metadata = source.lstat()
                if (
                    stat.S_ISLNK(source_metadata.st_mode)
                    or not stat.S_ISREG(source_metadata.st_mode)
                    or source_metadata.st_nlink != 1
                    or not _is_root_exclusive_entry(source_metadata)
                ):
                    raise OSError
                content = read_entire_stable_file(source)
            except (OSError, StableFileInputError) as exc:
                raise control_error(
                    "SOURCE_TREE_DRIFT",
                    relative_text,
                    "确认后的源码父链或文件身份不再满足不可变快照契约",
                    "不发布快照；恢复 root 独占的无链接源码树并重新生成 plan",
                ) from exc
            atomic_write(target, content, mode=stat.S_IMODE(source_metadata.st_mode) & ~0o022)
            files[relative_text] = sha256_bytes(content)
        if deployment_file_tree_digest(tuple(files.items())) != plan_snapshot_digest(context.plan):
            raise control_error(
                "SOURCE_TREE_DRIFT",
                "source-root",
                "确认后的源码内容与 plan 树身份不一致",
                "不发布快照；恢复不可变源码并重新生成 plan",
            )
        snapshot = {
            "schema": RELEASE_SNAPSHOT_SCHEMA,
            "commit": context.plan["source"]["commit"],
            "tree_digest": plan_snapshot_digest(context.plan),
            "files": files,
        }
        snapshot_layout = DeploymentReleaseLayout(staging)
        ensure_private_directory_chain(
            staging,
            snapshot_layout.snapshot_manifest.parent,
        )
        atomic_write(
            snapshot_layout.snapshot_manifest,
            canonical_json_bytes(snapshot) + b"\n",
            mode=0o600,
        )
        if context.instance_binding is not None:
            for path, content in instance_materials(context.instance_binding, snapshot_layout).items():
                atomic_write(path, content, mode=0o600)
        os.replace(staging, release_root)
        _fsync_directory(context.deployment_layout.releases)
    except BaseException:
        if path_entry_exists(staging):
            safe_remove_tree(staging, context.deployment_layout.releases)
        raise
    if not path_entry_exists(manifest_path):
        raise control_error(
            "RELEASE_SNAPSHOT_FAILED",
            "release snapshot",
            "发布快照缺少身份清单",
            "删除未完成候选后重试",
        )


def _release_member_digest(path: Path, relative: str) -> str:
    """将同句柄内容验证的失稳归入 release 漂移，保留调用方可恢复的错误定位。"""

    try:
        return package_file_identity(path, relative).sha256
    except (OSError, StableFileInputError) as exc:
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT", relative, "release 文件或父链在读取期间失稳",
            "保留现有目录，恢复原登记快照的文件身份后继续",
        ) from exc


def verify_release_snapshot(context: DeploymentPlanContext) -> None:
    """逐文件复核已持久化 release 快照与冻结 plan 完全一致。

    参数:
        context（DeploymentPlanContext）表示预期提交、树摘要、文件闭集和 release 根。

    异常:
        DeploymentControlError: 清单、文件闭集、单文件摘要或整体树摘要不一致时抛出。
    """

    try:
        _canonical_directory_metadata(context.release_root)
    except OSError as exc:
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "release 根不是规范无链接目录",
            "停止续跑并从原始提交重新制作 release",
        ) from exc
    manifest = load_json_file(
        context.release_layout.snapshot_manifest,
        label="release snapshot",
    )
    if (
        manifest.get("schema") != RELEASE_SNAPSHOT_SCHEMA
        or manifest.get("commit") != context.plan["source"]["commit"]
        or manifest.get("tree_digest") != plan_snapshot_digest(context.plan)
    ):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "既有 release 身份与 plan 不一致",
            "不要覆盖已有 release；使用新的输入重新生成 plan",
        )
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(context.tracked_files):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "release 文件闭集发生漂移",
            "停止续跑并检查发布快照完整性",
        )
    _verify_release_tree_closure(
        context.release_layout,
        tracked_files=context.tracked_files,
        require_candidate_materials=False,
        knowledge_binding=context.knowledge_query_binding,
        instance_binding=context.instance_binding,
    )
    ordered_digests: list[tuple[str, str]] = []
    for relative_text in context.tracked_files:
        expected_digest = files.get(relative_text)
        path = context.release_root / str(relative_text)
        if (
            not isinstance(expected_digest, str)
            or SHA256_HEX_PATTERN.fullmatch(expected_digest) is None
            or _release_member_digest(path, relative_text) != expected_digest
        ):
            raise control_error(
                "RELEASE_SNAPSHOT_DRIFT",
                str(relative_text),
                "release 文件内容发生漂移",
                "停止续跑并从原始提交重新制作 release",
            )
        ordered_digests.append((relative_text, expected_digest))
    if deployment_file_tree_digest(ordered_digests) != plan_snapshot_digest(context.plan):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "release 文件摘要闭集与冻结源码树身份不一致",
            "停止续跑并从原始提交重新制作 release",
        )
    _verify_package_snapshot(context.plan, context.release_root, files)


def _verify_package_snapshot(
    plan: Mapping[str, Any], release_root: Path, files: Mapping[str, str],
) -> DeploymentPackage | None:
    """闭合登记清单、包描述、原始源码、镜像角色及成员元数据；正文由调用方按用途核验。"""

    expected = plan_package_input(plan)
    if expected is None:
        return None
    try:
        raw = description_bytes(release_root / DEPLOYMENT_PACKAGE_DESCRIPTION)
        package = decode_deployment_package(raw)
        if (raw != package.canonical_bytes() or package.description_digest != expected["description_sha256"]
                or package.payload_digest != expected["payload_digest"]
                or package_snapshot_digest(package) != expected["snapshot_digest"]
                or package.source["commit"] != plan["source"]["commit"]
                or package.source["tree_digest"] != plan["source"]["tree_digest"]
                or package.source["commit_time"] != plan["build"]["build_time"]
                or package.recipe_digest != plan["build"]["recipe_digest"]
                or package.images != plan["build"]["prebuilt"]
                or package_snapshot_files(package) != tuple(sorted(files))
                or any(files[item.path] != item.sha256 for item in package.files)):
            raise ValueError("package_identity_changed")
        for item in package.files:
            metadata = (release_root / item.path).lstat()
            if (metadata.st_size != item.size_bytes
                    or stat.S_IMODE(metadata.st_mode) != (0o755 if item.executable else 0o644)):
                raise ValueError("package_member_metadata_changed")
        return package
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise control_error(
            "RELEASE_PACKAGE_DRIFT", "release package", "固定包描述、载荷、原始源码或镜像身份与登记计划不一致",
            "保留现有 release，核对原始包及登记 plan",
        ) from exc


def _verify_release_tree_closure(
    layout: DeploymentReleaseLayout,
    *,
    tracked_files: Sequence[str],
    require_candidate_materials: bool,
    knowledge_binding: Mapping[str, Any] | None = None,
    instance_binding: Mapping[str, Any] | None = None,
) -> None:
    """要求 release 只包含跟踪源码和布局登记的生成材料。

    参数:
        layout（DeploymentReleaseLayout）表示需要复核的 release 根及生成文件投影。
        tracked_files（Sequence[str]）表示源码快照清单登记的仓库相对文件。
        require_candidate_materials（bool）表示是否要求候选阶段生成材料全部存在。
        knowledge_binding（Mapping[str, Any] | None）表示本 release 的冻结查询绑定；非空时纳入对应
            生成材料，仅允许其中两个查询 Secret 叶子使用应用 UID/GID 和 ``0400``，父目录仍由 root 独占。

    异常:
        DeploymentControlError: 路径越界、对象类型/身份不安全、生成物缺失或出现未登记目录项时抛出。
    """

    root = layout.root
    try:
        root_metadata = _canonical_directory_metadata(root)
        if not _is_root_exclusive_entry(root_metadata):
            raise OSError
        tracked_paths: set[Path] = set()
        for relative_text in tracked_files:
            relative = Path(relative_text)
            if relative.is_absolute() or ".." in relative.parts:
                raise OSError
            tracked_paths.add(root / relative)
        generated_paths = set(layout.generated_files)
        if instance_binding is not None:
            generated_paths.update(layout.instance_generated_files)
            for path, expected in instance_materials(instance_binding, layout).items():
                if read_entire_stable_file(path) != expected:
                    raise OSError("冻结实例投影发生漂移")
        secret_paths: set[Path] = set()
        if knowledge_binding is not None:
            validate_knowledge_query_binding(dict(knowledge_binding))
            generated_paths.update(knowledge_query_generated_files(layout))
            secret_paths = {layout.knowledge_query_secret_root / name for name in KNOWLEDGE_QUERY_SECRET_NAMES}
        if tracked_paths & generated_paths:
            raise OSError
        allowed_files = tracked_paths | generated_paths
        required_files = tracked_paths | {layout.snapshot_manifest}
        if require_candidate_materials:
            required_files |= set(layout.candidate_generated_files)
            if knowledge_binding is not None:
                required_files.update(knowledge_query_generated_files(layout))

        allowed_directories = {root}
        for path in allowed_files:
            current = path.parent
            # 本次闭包已纳入的目录，其祖先也已闭合；不重复遍历同一父链。
            while current not in allowed_directories:
                if not current.is_relative_to(root):
                    raise OSError
                allowed_directories.add(current)
                current = current.parent
        actual_files: set[Path] = set()
        for item in root.rglob("*"):
            metadata = item.lstat()
            if (
                item.resolve(strict=True) != item
                or stat.S_ISLNK(metadata.st_mode)
                or (not _is_root_exclusive_entry(metadata) and item not in secret_paths)
            ):
                raise OSError
            if item in secret_paths and (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or (metadata.st_uid, metadata.st_gid, stat.S_IMODE(metadata.st_mode))
                != (RUNTIME_UID, RUNTIME_GID, 0o400)
            ):
                raise OSError
            if stat.S_ISDIR(metadata.st_mode):
                if item not in allowed_directories:
                    raise OSError
            elif not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise OSError
            elif item in allowed_files:
                actual_files.add(item)
            else:
                raise OSError
        if not required_files <= actual_files or not actual_files <= allowed_files:
            raise OSError
    except OSError as exc:
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "release 包含未登记对象、缺少生成材料或文件系统身份不安全",
            "不覆盖现有目录；核对原登记快照的文件闭集、生成材料及文件系统身份",
        ) from exc


def persist_run_document(path: Path, run: dict[str, Any]) -> None:
    """刷新统一更新时间并原子持久化一个部署 run journal。

    参数:
        path（Path）表示中央布局投影的精确 run journal 路径。
        run（dict[str, Any]）表示当前事务独占修改的可变 run 文档。
    """

    run["updated_at"] = utc_now()
    atomic_write(path, canonical_json_bytes(run) + b"\n", mode=0o600)


def load_deployment_index(layout: DeploymentLayout) -> dict[str, Any]:
    """读取只包含当前对象身份字段的部署索引。

    参数:
        layout（DeploymentLayout）表示索引唯一规范路径。

    返回:
        dict[str, Any]: 仅保留 plan、release 与候选引用身份的当前部署索引。

    异常:
        DeploymentControlError: 索引顶层或任一条目结构非法时抛出。
    """

    path = layout.deployment_index_file
    if not path_entry_exists(path):
        return {"schema": INDEX_SCHEMA, "deployments": {}}
    index = load_json_file(path, label="deployment index")
    deployments = index.get("deployments")
    if (
        set(index) != {"schema", "deployments"}
        or index.get("schema") != INDEX_SCHEMA
        or not isinstance(deployments, dict)
    ):
        raise control_error(
            "DEPLOYMENT_INDEX_INVALID",
            "deployment index",
            "部署索引结构非法",
            "停止并从 plan/run 文件人工恢复索引",
        )
    normalized: dict[str, dict[str, str]] = {}
    for plan_id, entry in deployments.items():
        if (
            not isinstance(plan_id, str)
            or PLAN_ID_PATTERN.fullmatch(plan_id) is None
            or not isinstance(entry, dict)
            or set(entry) != {"release_id", "candidate_ref"}
            or not isinstance(entry.get("release_id"), str)
            or _SAFE_REF_PATTERN.fullmatch(str(entry["release_id"])) is None
            or not isinstance(entry.get("candidate_ref"), str)
            or _SAFE_REF_PATTERN.fullmatch(str(entry["candidate_ref"])) is None
        ):
            raise control_error(
                "DEPLOYMENT_INDEX_INVALID",
                "deployment index",
                "部署索引条目未与 plan 身份闭合",
                "停止并从登记 plan/run 文件人工恢复索引",
            )
        normalized[plan_id] = {
            "release_id": str(entry["release_id"]),
            "candidate_ref": str(entry["candidate_ref"]),
        }
    return {
        "schema": INDEX_SCHEMA,
        "deployments": normalized,
    }


@dataclass(frozen=True)
class DeploymentIndexSnapshot:
    """一次审计请求内已经校验的不可变索引；返回结果前必须检查漂移。"""

    layout: DeploymentLayout
    deployments: Mapping[str, Mapping[str, str]]

    @classmethod
    def read(cls, layout: DeploymentLayout) -> DeploymentIndexSnapshot:
        """完整校验索引一次，并冻结每条登记身份。"""

        indexed = load_deployment_index(layout)["deployments"]
        return cls(layout, MappingProxyType({key: MappingProxyType(dict(value)) for key, value in indexed.items()}))

    def require_unchanged(self) -> None:
        """重新完整读取索引，拒绝在同一请求中混合不同登记状态。"""

        if load_deployment_index(self.layout)["deployments"] != self.deployments:
            raise control_error(
                "DEPLOYMENT_INDEX_DRIFT",
                "deployment index",
                "部署索引在查询期间发生变化",
                "保持服务不变并重新查询",
            )


def registered_candidate_network(
    layout: DeploymentLayout,
    candidate_ref: str,
    *,
    expected_project: str,
) -> RegisteredCandidateNetwork | None:
    """从显式索引和 plan 恢复候选冻结 slot，不按对象名称猜测。

    参数:
        layout（DeploymentLayout）表示索引和 plan 的规范控制目录。
        candidate_ref（str）表示由冻结输入确定的候选引用。
        expected_project（str）表示该候选必须绑定的 Compose 项目。

    返回:
        RegisteredCandidateNetwork | None: 已登记时返回有类型的网络槽位与项目绑定；没有登记时为
            ``None``。

    异常:
        DeploymentControlError: 同一候选匹配多个 plan 或登记证据不一致时抛出。
    """

    matches = tuple(
        (plan_id, entry)
        for plan_id, entry in load_deployment_index(layout)["deployments"].items()
        if entry["candidate_ref"] == candidate_ref
    )
    if not matches:
        return None
    if len(matches) != 1:
        raise control_error(
            "CANDIDATE_REGISTRATION_AMBIGUOUS",
            "deployment index",
            "同一候选输入登记了多个 plan",
            "停止并核对索引、plan 与 run journal",
        )
    plan_id, _entry = matches[0]
    plan, loaded_layout = load_registered_plan(layout.plan_file(plan_id))
    candidate = plan.get("candidate")
    release = plan.get("release")
    if (
        loaded_layout.root != layout.root
        or plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS
        or plan.get("plan_id") != plan_id
        or not isinstance(candidate, dict)
        or not isinstance(release, dict)
        or release.get("candidate_ref") != candidate_ref
        or candidate.get("project_name") != expected_project
        or type(candidate.get("network_slot")) is not int
    ):
        raise control_error(
            "CANDIDATE_REGISTRATION_INVALID",
            "registered candidate plan",
            "索引、候选引用、项目或网络 slot 证据不一致",
            "不要创建第二候选；核对原始 plan 与 run journal",
        )
    return RegisteredCandidateNetwork(
        slot=int(candidate["network_slot"]),
        compose_project=expected_project,
    )


def update_index(
    layout: DeploymentLayout,
    *,
    plan_id: str,
    release_id: str,
    candidate_ref: str,
) -> None:
    """以 CAS 身份语义写入一个 plan 的显式对象索引。

    参数:
        layout（DeploymentLayout）表示索引唯一规范路径。
        plan_id（str）表示部署计划内容摘要标识。
        release_id（str）表示该计划唯一 release 快照标识。
        candidate_ref（str）表示该计划唯一候选引用。

    异常:
        DeploymentControlError: 既有 plan 条目的 release 或候选身份发生漂移时抛出。
    """

    path = layout.deployment_index_file
    index = load_deployment_index(layout)
    deployments = index["deployments"]
    existing = deployments.get(plan_id)
    identity = {
        "release_id": release_id,
        "candidate_ref": candidate_ref,
    }
    if isinstance(existing, dict) and any(existing.get(key) != value for key, value in identity.items()):
        raise control_error(
            "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
            "deployment index",
            "plan ID 对应的 release 或候选引用发生漂移",
            "停止并核对原始 plan 与 run journal",
        )
    conflicting_plan = next(
        (
            registered_plan_id
            for registered_plan_id, registered_identity in deployments.items()
            if registered_plan_id != plan_id
            and (
                registered_identity.get("release_id") == release_id
                or registered_identity.get("candidate_ref") == candidate_ref
            )
        ),
        None,
    )
    if conflicting_plan is not None:
        raise control_error(
            "DEPLOYMENT_INDEX_ASSET_IDENTITY_REUSED",
            "deployment index",
            "不同 plan 不得复用已登记 release 或 candidate 重资产身份",
            "重新生成绑定当前安装记录摘要的 candidate/release 身份",
        )
    deployments[plan_id] = identity
    atomic_write(path, canonical_json_bytes(index) + b"\n", mode=0o600)


def require_index_registration(
    layout: DeploymentLayout,
    plan: Mapping[str, Any],
    *,
    require_registered: bool,
    index_snapshot: DeploymentIndexSnapshot | None = None,
) -> None:
    """要求 plan 已按精确 release 与候选身份登记。

    参数:
        layout（DeploymentLayout）表示索引及 run 所属的唯一部署根。
        plan（Mapping[str, Any]）表示提供 plan、release 与 candidate 身份的冻结计划。
        require_registered（bool）表示当前阶段是否必须已经存在索引条目。
        index_snapshot（DeploymentIndexSnapshot | None）表示同一部署根的已校验索引；为空时读取现场索引，
            复用快照的调用方须在扫描结束后复核漂移。

    异常:
        DeploymentControlError: 必需条目缺失、plan 身份不完整或索引身份漂移时抛出。
    """

    if index_snapshot is not None and index_snapshot.layout.root != layout.root:
        raise control_error(
            "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
            "deployment index",
            "索引快照与 plan 的部署根不一致",
            "停止操作并核对登记路径",
        )
    if index_snapshot is None and not path_entry_exists(layout.deployment_index_file):
        if require_registered:
            raise control_error(
                "DEPLOYMENT_INDEX_INVALID",
                "deployment index",
                "正式事务缺少已登记 plan 索引",
                "停止操作并从候选 plan/run 恢复索引",
            )
        return
    plan_id = plan.get("plan_id")
    release = plan.get("release")
    if (
        not isinstance(plan_id, str)
        or not isinstance(release, Mapping)
        or not isinstance(release.get("release_id"), str)
        or not isinstance(release.get("candidate_ref"), str)
    ):
        raise control_error(
            "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
            "deployment index",
            "run journal 缺少可登记的 plan 身份",
            "停止并核对冻结 plan 与 run journal",
        )
    deployments = load_deployment_index(layout)["deployments"] if index_snapshot is None else index_snapshot.deployments
    if plan_id not in deployments:
        if require_registered:
            raise control_error(
                "DEPLOYMENT_INDEX_INVALID",
                "deployment index",
                "正式事务的 plan 未登记在索引",
                "停止操作并从候选 plan/run 恢复索引",
            )
        return
    existing = deployments[plan_id]
    if existing.get("release_id") != release["release_id"] or existing.get("candidate_ref") != release["candidate_ref"]:
        raise control_error(
            "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
            "deployment index",
            "plan ID 对应的 release 或候选引用发生漂移",
            "停止并核对原始 plan 与 run journal",
        )


def require_registered_run_identity(
    run: Mapping[str, Any],
    plan: Mapping[str, Any],
) -> None:
    """核对 run 与登记 plan 的 Schema、身份，以及临时容器登记格式。

    参数:
        run（Mapping[str, Any]）表示从规范 run 路径读取的 journal。
        plan（Mapping[str, Any]）表示已经通过内容身份校验的登记 plan。

    异常:
        DeploymentControlError: journal Schema、plan ID 不匹配或临时容器身份格式非法时抛出。
    """

    if (
        plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS
        or run.get("schema") != RUN_SCHEMA
        or run.get("plan_id") != plan.get("plan_id")
    ):
        raise control_error(
            "RUN_JOURNAL_DRIFT",
            "deployment run",
            "run journal 的 Schema 或 plan 身份与登记计划不一致",
            "停止操作并从该 plan 的原子 journal 恢复一致身份",
        )
    pending_temporary_container_id(run)


def _load_registered_plan_envelope(
    plan_path: Path,
) -> tuple[dict[str, Any], DeploymentLayout]:
    """读取内容寻址、路径规范且符合当前 Schema 的登记 plan。

    参数:
        plan_path（Path）表示操作者明确传入的 plan JSON 绝对路径。

    返回:
        tuple[dict[str, Any], DeploymentLayout]: 内容摘要有效的 plan 与所属布局。

    异常:
        DeploymentControlError: Schema、文件名、plan 所属目录或 plan ID 摘要不一致时抛出。
    """

    plan = load_json_file(plan_path, label="deployment plan")
    plan_id = plan.get("plan_id")
    if (
        not isinstance(plan_id, str)
        or PLAN_ID_PATTERN.fullmatch(plan_id) is None
        or plan_path.name != f"{plan_id}.json"
    ):
        raise control_error(
            "PLAN_REGISTRATION_INVALID",
            "plan",
            "plan 不属于规范登记目录或身份非法",
            "使用 candidate 输出的原始 plan 路径",
        )
    if plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS:
        raise control_error(
            "PLAN_SCHEMA_UNSUPPORTED",
            "plan",
            "登记 plan Schema 与当前合同不一致",
            "从受信源码生成当前计划",
        )
    try:
        layout = DeploymentLayout.from_plan_file(plan_path)
    except ValueError as exc:
        raise control_error(
            "PLAN_REGISTRATION_INVALID",
            "plan",
            "plan 不属于 DeploymentLayout 规范投影",
            "使用 candidate 输出的原始 plan 路径",
        ) from exc
    expected = dict(plan)
    expected.pop("plan_id")
    if sha256_bytes(canonical_json_bytes(expected))[:PLAN_ID_HEX_LENGTH] != plan_id:
        raise control_error(
            "PLAN_IDENTITY_DRIFT",
            "plan",
            "plan 内容与 plan ID 不一致",
            "停止并使用未修改的登记 plan",
        )
    return plan, layout


def load_registered_plan(plan_path: Path) -> tuple[dict[str, Any], DeploymentLayout]:
    """读取当前 Schema 的规范登记 plan 并核对执行操作合同。

    参数:
        plan_path（Path）表示部署索引指向的规范登记 plan 文件。

    返回:
        tuple[dict[str, Any], DeploymentLayout]: 内容身份有效的当前 Schema plan 与所属部署布局。

    异常:
        DeploymentControlError: 路径、Schema、内容摘要或操作合同不满足登记约束时抛出。
    """

    plan, layout = _load_registered_plan_envelope(plan_path)
    require_executable_plan(plan, layout)
    return plan, layout


def require_executable_plan(plan: Mapping[str, Any], layout: DeploymentLayout) -> None:
    """核验已读取计划的当前 Schema、运维操作合同及所属实例身份。"""

    if plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS:
        raise control_error(
            "PLAN_SCHEMA_UNSUPPORTED", "plan", "登记 plan Schema 与当前合同不一致", "从受信源码生成当前计划"
        )
    if plan.get("deployment_kind") != "install":
        raise control_error(
            "DEPLOYMENT_KIND_INVALID", "deployment plan", "仅允许执行首装计划", "在空实例中生成当前安装计划"
        )
    plan_package_input(plan)
    plan_operations_contract(plan)
    require_plan_instance_identity(plan, layout)


def require_plan_instance_identity(plan: Mapping[str, Any], layout: DeploymentLayout) -> None:
    """执行计划必须冻结本根身份、名称、子网及绑定摘要。"""

    from agent_contracts.deployment.configuration import parse_deployment_command_name, parse_deployment_network_cidr
    from agent_contracts.deployment.instance import DeploymentInstanceIdentity

    value = plan.get("instance")
    inputs = plan.get("inputs")
    try:
        if (
            not isinstance(value, dict)
            or set(value) != {"instance_id", "command_name", "network_cidr"}
            or value.get("instance_id") != DeploymentInstanceIdentity(layout.root).instance_id
            or not isinstance(inputs, dict)
            or not isinstance(inputs.get("instance_binding_digest"), str)
            or SHA256_HEX_PATTERN.fullmatch(inputs["instance_binding_digest"]) is None
            or not isinstance(inputs.get("protected_instances_digest"), str)
            or SHA256_HEX_PATTERN.fullmatch(inputs["protected_instances_digest"]) is None
        ):
            raise ValueError
        parse_deployment_command_name(value["command_name"])
        parse_deployment_network_cidr(value["network_cidr"])
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "PLAN_INSTANCE_IDENTITY_INVALID",
            "instance",
            "执行计划没有冻结该部署根的完整实例身份",
            "使用该实例生成且未修改的当前计划",
        ) from exc


def load_registered_run(
    plan_path: Path,
    *,
    index_snapshot: DeploymentIndexSnapshot | None = None,
) -> tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]:
    """从规范登记路径读取 Schema 与索引身份闭合的 plan/run 对。

    参数:
        plan_path（Path）表示部署索引指向的规范 plan 文件。
        index_snapshot（DeploymentIndexSnapshot | None）表示只读扫描共用的已校验索引；扫描结束必须复核漂移。
            事务动作默认不传入，每次重新读取现场索引。

    返回:
        tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]: 内容身份有效的 plan、所属布局和与其
        Schema、plan ID 及索引身份闭合的 run journal。

    异常:
        DeploymentControlError: plan、索引或 run 身份任一证据漂移时抛出。
    """

    plan, layout = load_registered_plan(plan_path)
    require_index_registration(layout, plan, require_registered=True, index_snapshot=index_snapshot)
    run = load_json_file(
        layout.run_file(str(plan["plan_id"])),
        label="deployment run",
    )
    require_registered_run_identity(run, plan)
    return plan, layout, run


def load_registered_audit_run(
    plan_path: Path,
    *,
    index_snapshot: DeploymentIndexSnapshot | None = None,
) -> tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]:
    """核对受支持 plan/run 的内容、索引身份及状态，用于只读审计。

    审计不重放 operations、阶段图或执行参数；执行入口仍使用 ``load_registered_run``。

    参数:
        plan_path（Path）表示部署索引投影的精确 plan 文件。
        index_snapshot（DeploymentIndexSnapshot | None）表示同次扫描共享的已校验索引；为空时独立读取，
            复用时由调用方在扫描结束后检查漂移。

    返回:
        tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]: 内容寻址 plan、布局及当前 run 原文。

    异常:
        DeploymentControlError: 路径、摘要、索引、release/candidate 身份、Schema 对或状态不闭合时
        抛出。
    """

    plan, layout = _load_registered_plan_envelope(plan_path)
    require_index_registration(layout, plan, require_registered=True, index_snapshot=index_snapshot)
    plan_id = str(plan["plan_id"])
    run = load_json_file(
        layout.run_file(plan_id),
        label="deployment audit run",
    )
    if run.get("schema") != RUN_SCHEMA or run.get("plan_id") != plan_id:
        raise control_error(
            "DEPLOYMENT_AUDIT_IDENTITY_DRIFT",
            "deployment history",
            "登记 plan/run 的 Schema 对或 plan 身份不一致",
            "保持服务不变并核对精确索引、plan 与 run journal",
        )
    try:
        parse_str_enum(DeploymentRunStatus, run.get("status"))
    except (TypeError, ValueError) as exc:
        raise control_error(
            "DEPLOYMENT_RUN_STATUS_INVALID",
            "deployment history",
            "登记 run 状态不属于中央审计闭集",
            "保持服务不变并核对精确 run journal",
        ) from exc
    return plan, layout, run


def registered_release_root(
    plan: Mapping[str, Any],
    layout: DeploymentLayout,
) -> Path:
    """从登记 plan 和部署布局派生唯一 release 根。

    参数:
        plan（Mapping[str, Any]）表示已通过内容摘要校验的部署计划。
        layout（DeploymentLayout）表示该 plan 所属控制目录布局。

    返回:
        Path: 不通过目录扫描、仅由登记 release ID 派生的快照根。

    异常:
        DeploymentControlError: release ID 缺失或不符合安全引用格式时抛出。
    """

    release = plan.get("release")
    release_id = release.get("release_id") if isinstance(release, dict) else None
    if not isinstance(release_id, str) or _SAFE_REF_PATTERN.fullmatch(release_id) is None:
        raise control_error(
            "PLAN_RELEASE_INVALID",
            "release",
            "plan 登记 release 身份非法",
            "使用未修改的登记 plan",
        )
    return layout.release_layout(release_id).root


def require_layout_release_path(
    layout: DeploymentLayout,
    release_root: Path,
    *,
    key: str,
) -> Path:
    """要求活动或 journal release 精确位于登记部署布局。

    参数:
        layout（DeploymentLayout）表示唯一受控 releases 根。
        release_root（Path）表示由活动指针或 run journal 取得的已解析 release 路径。
        key（str）表示固定诊断组件名，不包含路径值。

    返回:
        Path: 与 ``layout.release_layout(release_id).root`` 完全相同的原路径。

    异常:
        DeploymentControlError: 名称非法或同名目录位于部署布局之外时抛出。
    """

    try:
        layout.release_id_from_root(release_root)
    except ValueError as exc:
        raise control_error(
            "ACTIVE_RELEASE_LAYOUT_DRIFT",
            key,
            "活动或 journal release 不属于登记部署布局的精确路径",
            "不停止服务；恢复指向登记 release 根的活动指针或 journal",
        ) from exc
    return release_root


def _release_snapshot_relative_parts(value: object) -> tuple[str, ...] | None:
    """把机器清单键解析为不会被宿主路径语义重解释的 POSIX 相对路径片段。"""

    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\x00" in value:
        return None
    parts = tuple(value.split("/"))
    if any(part in {"", ".", ".."} or ":" in part for part in parts):
        return None
    return parts


def verify_registered_release(
    plan: Mapping[str, Any],
    release_root: Path,
    *,
    include_image_payload: bool = True,
) -> None:
    """在任何正式副作用前复核 release 文件闭集和配置投影摘要。

    参数:
        plan（Mapping[str, Any]）表示冻结源码、机器输入和 Profile 摘要的登记计划。
        release_root（Path）表示该计划唯一 release 快照根。
        include_image_payload（bool）表示是否核对包镜像归档正文。管理入口生成可关闭，仍核对
            镜像的明确角色、大小、模式和精确成员闭集；完整验收仍需读取全部内容。

    异常:
        DeploymentControlError: 清单、所选正文、机器真源或 Profile 摘要发生漂移时抛出。
    """

    release_layout = DeploymentReleaseLayout(release_root)
    manifest = load_json_file(
        release_layout.snapshot_manifest,
        label="release snapshot",
    )
    source = plan.get("source")
    if (
        manifest.get("schema") != RELEASE_SNAPSHOT_SCHEMA
        or not isinstance(source, dict)
        or manifest.get("commit") != source.get("commit")
        or manifest.get("tree_digest") != plan_snapshot_digest(plan)
    ):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "登记 release 身份与 plan 不一致",
            "保留现有目录，核对原登记快照的提交、源码树摘要与身份清单",
        )
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "登记 release 文件闭集缺失",
            "保留现有目录，核对原登记快照身份清单中的文件闭集",
        )
    tracked_parts: dict[str, tuple[str, ...]] = {}
    for relative_text in files:
        parts = _release_snapshot_relative_parts(relative_text)
        if not isinstance(relative_text, str) or parts is None:
            raise control_error(
                "RELEASE_SNAPSHOT_DRIFT",
                "release snapshot",
                "登记 release 文件闭集包含非规范相对路径",
                "不停止服务，恢复原始 release 快照",
            )
        tracked_parts[relative_text] = parts
    tracked_files = tuple(tracked_parts)
    inputs = plan.get("inputs")
    if not isinstance(inputs, dict):
        raise control_error("PLAN_INPUT_DRIFT", "plan inputs", "plan 输入摘要结构非法", "使用未修改的登记 plan")
    instance_binding = None
    if "instance" in plan:
        instance_binding = load_json_file(release_layout.instance_binding, label="instance binding")
        if (
            sha256_bytes(canonical_json_bytes(instance_binding) + b"\n") != inputs.get("instance_binding_digest")
            or {key: instance_binding.get(key) for key in ("instance_id", "command_name", "network_cidr")}
            != plan["instance"]
            or Path(str(instance_binding.get("deployment_root"))) != release_root.parent.parent
        ):
            raise control_error(
                "INSTANCE_BINDING_DRIFT",
                "instance",
                "实例绑定未与登记 plan、部署根闭合",
                "保持现有服务并恢复原冻结材料",
            )
    query_digest_keys = {"knowledge_query_binding_digest", "knowledge_query_compose_digest"}
    if not query_digest_keys <= inputs.keys():
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "knowledge query binding",
            "登记 plan 缺少完整查询材料摘要",
            "恢复原 release 完整冻结材料",
        )
    knowledge_binding = load_json_file(release_layout.knowledge_query_binding, label="knowledge query binding")
    try:
        validate_knowledge_query_binding(knowledge_binding)
    except ValueError as error:
        raise control_error(
            "PLAN_INPUT_DRIFT", "knowledge query binding", "登记知识绑定结构非法", "恢复原 release 完整冻结材料"
        ) from error
    if sha256_bytes(canonical_json_bytes(knowledge_binding) + b"\n") != inputs[
        "knowledge_query_binding_digest"
    ] or sha256_bytes(read_entire_stable_file(release_layout.knowledge_compose)) != inputs[
        "knowledge_query_compose_digest"
    ]:
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "knowledge query binding",
            "登记知识绑定或 Compose 投影发生漂移",
            "保持原计划材料，不能从现场安装重新生成",
        )
    from deploy.control_plane.knowledge_query import verify_query_secret_copies

    verify_query_secret_copies(knowledge_binding, release_layout)
    _verify_release_tree_closure(
        release_layout,
        tracked_files=tracked_files,
        require_candidate_materials=True,
        knowledge_binding=knowledge_binding,
        instance_binding=instance_binding,
    )
    package = _verify_package_snapshot(plan, release_root, files)
    omitted_payloads = (
        {image["archive"] for image in package.images.values()}
        if package is not None and not include_image_payload else set()
    )
    ordered_digests: list[tuple[str, str]] = []
    for relative_text, expected_digest in files.items():
        if (
            not isinstance(expected_digest, str)
            or (relative_text not in omitted_payloads
                and _release_member_digest(release_root.joinpath(*tracked_parts[relative_text]), relative_text)
                != expected_digest)
        ):
            raise control_error(
                "RELEASE_SNAPSHOT_DRIFT",
                "release snapshot",
                "登记 release 文件内容发生漂移",
                "保留现有目录，核对原登记快照的源码文件与冻结内容摘要",
            )
        ordered_digests.append((relative_text, expected_digest))
    if deployment_file_tree_digest(sorted(ordered_digests)) != plan_snapshot_digest(plan):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "登记 release 文件摘要闭集与 plan 源码树身份不一致",
            "不停止服务，恢复原始 release 快照",
        )
    for spec in DEPLOYMENT_RELEASE_INPUT_SPECS:
        expected_digest = inputs.get(spec.digest_key)
        input_path = registered_release_input_path(
            release_root,
            spec,
            manifest_files=files,
        )
        if sha256_bytes(read_entire_stable_file(input_path)) != expected_digest:
            raise control_error(
                "PLAN_INPUT_DRIFT",
                spec.digest_key,
                "登记 release 机器真源发生漂移",
                "保留现有目录，核对原计划登记的机器输入文件与冻结摘要",
            )
    profile_values = parse_env_file(
        release_layout.profile_snapshot,
        label="release profile",
    )
    if sha256_bytes(render_env(profile_values)) != inputs.get("profile_digest"):
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "profile",
            "候选验收使用的 Profile 发生漂移",
            "保留现有目录，核对原候选验收使用的 Profile 快照与冻结摘要",
        )


def registered_release_input_path(
    release_root: Path,
    spec: DeploymentReleaseInputSpec,
    *,
    manifest_files: Mapping[object, object] | None = None,
) -> Path:
    """按中央输入规格核验 release 规范路径及其快照登记摘要。

    参数:
        release_root（Path）表示不可变登记 release 根。
        spec（DeploymentReleaseInputSpec）表示当前 release 输入职责。
        manifest_files（Mapping[object, object] | None）表示已读取的快照文件摘要闭集；为空时从
            release 自身清单稳定读取。

    返回:
        Path: 清单登记、普通无链接且内容摘要匹配的规范文件。

    异常:
        DeploymentControlError: 清单登记缺失、路径不安全或文件内容漂移时抛出。
    """

    files = manifest_files
    if files is None:
        manifest = load_json_file(
            DeploymentReleaseLayout(release_root).snapshot_manifest,
            label="release snapshot",
        )
        loaded_files = manifest.get("files")
        if not isinstance(loaded_files, Mapping):
            raise control_error(
                "RELEASE_INPUT_PATH_INVALID",
                spec.digest_key,
                "登记 release 缺少可解析机器输入的文件闭集",
                "保持服务不变并恢复原始 release 快照清单",
            )
        files = loaded_files

    parts = _release_snapshot_relative_parts(spec.relative_path)
    expected_digest = files.get(spec.relative_path)
    if parts is None or not isinstance(expected_digest, str) or SHA256_HEX_PATTERN.fullmatch(expected_digest) is None:
        raise control_error(
            "RELEASE_INPUT_PATH_INVALID",
            spec.digest_key,
            "登记 release 输入的规范路径缺失或摘要格式非法",
            "保持服务不变并恢复规范快照清单",
        )
    selected = release_root.joinpath(*parts)
    try:
        _canonical_directory_metadata(selected.parent)
        metadata = selected.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise OSError
        actual_digest = sha256_bytes(read_entire_stable_file(selected))
    except OSError as exc:
        raise control_error(
            "RELEASE_INPUT_PATH_INVALID",
            spec.digest_key,
            "登记 release 输入不是稳定普通文件",
            "保持服务不变并恢复原始 release 快照",
        ) from exc
    if actual_digest != expected_digest:
        raise control_error(
            "RELEASE_INPUT_PATH_INVALID",
            spec.digest_key,
            "登记 release 输入内容与快照摘要不一致",
            "保持服务不变并恢复未修改的 release 输入",
        )
    return selected


def verify_registered_release_environment(
    release_root: Path,
    *,
    allowed_digests: Iterable[object],
) -> None:
    """要求 release 私有 env 精确匹配 plan 允许的候选或生产投影。

    参数:
        release_root（Path）表示即将供 Compose 消费的登记 release。
        allowed_digests（Iterable[object]）表示当前事务状态允许的规范环境摘要。

    异常:
        DeploymentControlError: 允许摘要非法、env 不可读或内容不属于冻结投影时抛出。
    """

    raw_expected = tuple(allowed_digests)
    if not raw_expected or any(
        not isinstance(digest, str) or SHA256_HEX_PATTERN.fullmatch(digest) is None for digest in raw_expected
    ):
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "resolved env",
            "plan 缺少当前事务状态允许的 resolved env 摘要",
            "不改变服务，使用未修改且已验收的登记 plan",
        )
    expected = frozenset(digest for digest in raw_expected if isinstance(digest, str))
    try:
        actual = sha256_bytes(read_entire_stable_file(DeploymentReleaseLayout(release_root).resolved_environment))
    except OSError as exc:
        raise control_error(
            "RELEASE_ENVIRONMENT_DRIFT",
            "resolved env",
            "release 私有环境无法稳定读取",
            "不执行 Compose；恢复 plan 生成的私有环境后从同一 journal 继续",
        ) from exc
    if actual not in expected:
        raise control_error(
            "RELEASE_ENVIRONMENT_DRIFT",
            "resolved env",
            "release 私有环境不再匹配该 plan 的候选或生产投影",
            "不执行 Compose；恢复 plan 生成的私有环境后从同一 journal 继续",
        )


def plan_history_digest(
    entries: Sequence[_InstallPlanHistoryEntry],
) -> str:
    """对同一历史条目投影生成 seed 与 cleanup preview 共用的规范摘要。

    参数:
        entries（Sequence[_InstallPlanHistoryEntry]）表示按稳定顺序闭合的登记历史条目。

    返回:
        str: 规范历史文档的 64 位小写 SHA-256 摘要。
    """

    document = {
        "schema": _INSTALL_PLAN_HISTORY_SCHEMA,
        "deployments": [entry.as_dict() for entry in entries],
    }
    return sha256_bytes(canonical_json_bytes(document))


def install_plan_history_snapshot(
    layout: DeploymentLayout,
) -> _InstallPlanHistorySnapshot:
    """从唯一索引和每个精确 run 构造 cleanup 与身份共同消费的历史真源。

    参数:
        layout（DeploymentLayout）表示 plan、run 和唯一历史索引所在的受控部署布局。

    返回:
        _InstallPlanHistorySnapshot: 绑定布局根、规范条目及内容摘要的不可变历史快照。
    """

    snapshot = DeploymentIndexSnapshot.read(layout)
    indexed = snapshot.deployments
    entries: list[_InstallPlanHistoryEntry] = []
    run_file_digests: dict[Path, str] = {}
    for plan_id, identity in sorted(indexed.items()):
        run_path = layout.run_file(plan_id)
        run_digest_before = file_state_digest(run_path)
        _plan, _registered_layout, run = load_registered_audit_run(
            layout.plan_file(plan_id),
            index_snapshot=snapshot,
        )
        run_digest_after = file_state_digest(run_path)
        if run_digest_before != run_digest_after:
            raise control_error(
                "INSTALL_PLAN_HISTORY_DRIFT",
                "install plan history",
                "run journal 在安装记录读取期间发生变化",
                "保持服务不变并在部署锁内重新生成 plan",
            )
        run_file_digests[run_path] = run_digest_after
        run_schema = run.get("schema")
        run_state = {key: run[key] for key in _INSTALL_RELEVANT_RUN_FIELDS if key in run}
        entries.append(
            _InstallPlanHistoryEntry(
                plan_id=plan_id,
                release_id=str(identity["release_id"]),
                candidate_ref=str(identity["candidate_ref"]),
                run_schema=str(run_schema),
                status=run["status"],
                run_state_digest=sha256_bytes(canonical_json_bytes(run_state)),
            )
        )
    snapshot.require_unchanged()
    if any(file_state_digest(path) != digest for path, digest in run_file_digests.items()):
        raise control_error(
            "INSTALL_PLAN_HISTORY_DRIFT",
            "install plan history",
            "索引或安装进度在历史摘要期间发生变化",
            "保持服务不变并在部署锁内重新生成 plan",
        )
    return _InstallPlanHistorySnapshot(
        layout_root=Path(os.path.abspath(layout.root)),
        entries=tuple(entries),
        digest=plan_history_digest(entries),
    )


def registered_pointer_path(policy: EdgeRuntimePolicyDocument) -> Path:
    """从已校验运行策略投影唯一活动 release 指针路径。

    参数:
        policy（EdgeRuntimePolicyDocument）表示边缘类型化加载器已闭合的运行策略。

    返回:
        Path: systemd 生命周期策略登记的绝对 release 指针路径。
    """

    return policy.policy.systemd.release_pointer_path


def active_release_path(policy: EdgeRuntimePolicyDocument | DeploymentLayout) -> Path | None:
    """读取实例布局或已冻结策略登记的活动 release 指针。

    参数:
        policy（EdgeRuntimePolicyDocument | DeploymentLayout）表示冻结策略或明确选定的实例布局。

    返回:
        Path | None: 指针存在时返回其中登记的绝对 release 路径；文件缺失时为 ``None``。

    异常:
        DeploymentControlError: 指针不可读或内容不是绝对路径时抛出。
    """

    pointer = policy.active_release_pointer if isinstance(policy, DeploymentLayout) else registered_pointer_path(policy)
    try:
        pointer.lstat()
    except FileNotFoundError:
        return None
    try:
        return resolve_release_pointer(pointer)
    except (EdgeSecurityError, OSError) as exc:
        raise control_error(
            "ACTIVE_RELEASE_POINTER_INVALID",
            "current release",
            "当前 release 指针或目标目录不可稳定解析",
            "由 edge install 恢复指针",
            human_locations=diagnostic_locations(exc, pointer),
        ) from exc
