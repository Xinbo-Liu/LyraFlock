"""持久构建唤醒记录与事件代次；不读取或裁决知识业务状态。"""

from __future__ import annotations

import heapq
import json
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Final

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    ManagementFollowUpV1,
)
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1

_TASK_STATE_ROOT: Final[Path] = Path(KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH)

_BUILD_WAKE_MARKER_SUFFIX_V1: Final[str] = ".build-wake.json"

_BUILD_WAKE_SCAN_LIMIT_V1: Final[int] = 32

_BUILD_WAKE_RETRY_NS_V1: Final[int] = 55_000_000_000

_BUILD_WAKE_DEFER_NS_V1: Final[int] = 600_000_000_000

def _build_wake_marker_path_v1(state_root: Path, operation_ref: str) -> Path:
    """将已验真的构建操作引用映射到唯一 root 私有恢复文件。"""

    try:
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
    except ValueError:
        raise LocalLauncherFailure("broker_build_wake_identity_invalid") from None
    return state_root / (operation_ref + _BUILD_WAKE_MARKER_SUFFIX_V1)


def _require_build_wake_root_binding_v1(root: Path, descriptor: int, expected: os.stat_result) -> None:
    """取得锁后和释放前核对同一目录 inode、权限与名字绑定。"""
    current = os.fstat(descriptor)
    try:
        named = os.lstat(root)
    except FileNotFoundError as error:
        raise OSError("构建唤醒目录的名字绑定缺失") from error
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_uid, current.st_gid, stat.S_IMODE(current.st_mode)) != (0, 0, 0o700)
        or not os.path.samestat(expected, current)
        or not os.path.samestat(current, named)
        or (named.st_uid, named.st_gid, named.st_mode) != (current.st_uid, current.st_gid, current.st_mode)
    ):
        raise LocalLauncherFailure("broker_build_wake_directory_invalid")


@contextmanager
def _locked_build_wake_root_v1(
    root: Path, *, deployment_paths: DeploymentPathsV1, locked_parent_descriptor: int | None = None,
) -> Iterator[int]:
    """沿已锁定目录操作并在退出时复核目录与部署绑定；借入锁仍由调用方持有和释放。"""
    import fcntl

    details = os.fstat(locked_parent_descriptor) if locked_parent_descriptor is not None else None
    with ExitStack() as guards:
        if deployment_paths.approved_root is not None:
            descriptor, _ = guards.enter_context(deployment_paths.open_host_parent(root / ".build-wake-parent"))
        else:
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _task_files._O_CLOEXEC_V1)
            guards.callback(os.close, descriptor)
        if details is None:
            details = os.fstat(descriptor)
        _require_build_wake_root_binding_v1(root, descriptor, details)
        if locked_parent_descriptor is None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        else:
            descriptor = locked_parent_descriptor
        try:
            _require_build_wake_root_binding_v1(root, descriptor, details)
            try:
                yield descriptor
            finally:
                _require_build_wake_root_binding_v1(root, descriptor, details)
        finally:
            if locked_parent_descriptor is None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)


def _build_wake_marker_bytes_v1(operation_ref: str, generation: int, next_retry_at_ns: int) -> bytes:
    return canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "operation_ref": operation_ref,
            "generation": generation,
            "next_retry_at_ns": str(next_retry_at_ns),
        }
    )


def _read_build_wake_marker_v1(
    path: Path,
    operation_ref: str,
    *,
    parent_descriptor: int,
) -> tuple[int, int]:
    payload = _task_files._read_owned_file_at_v1(
        path.name, parent=parent_descriptor, owner_uid=0, owner_gid=0, mode=0o400, maximum_bytes=512,
    )
    try:
        value = json.loads(payload)
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "operation_ref", "generation", "next_retry_at_ns"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
            or value["operation_ref"] != operation_ref
            or type(value["generation"]) is not int
            or not 1 <= value["generation"] < 2**53
            or not isinstance(value["next_retry_at_ns"], str)
            or re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", value["next_retry_at_ns"]) is None
            or int(value["next_retry_at_ns"]) >= 2**63
            or payload
            != _build_wake_marker_bytes_v1(operation_ref, value["generation"], int(value["next_retry_at_ns"]))
        ):
            raise ValueError("marker identity")
        return value["generation"], int(value["next_retry_at_ns"])
    except (KeyError, TypeError, ValueError):
        raise LocalLauncherFailure("broker_build_wake_identity_invalid") from None


def _replace_build_wake_marker_v1(
    path: Path,
    operation_ref: str,
    generation: int,
    next_retry_at_ns: int,
    *,
    parent_descriptor: int,
) -> None:
    """在私有目录中原子替换完整记录，崩溃前后只见旧版或新版。"""

    temporary = path.with_name(path.name + ".tmp." + secrets.token_hex(8))
    try:
        _task_files._publish_create_new_v1(
            temporary,
            _build_wake_marker_bytes_v1(operation_ref, generation, next_retry_at_ns),
            0o400,
            parent_descriptor=parent_descriptor,
        )
        os.replace(temporary.name, path.name, src_dir_fd=parent_descriptor, dst_dir_fd=parent_descriptor)
        os.fsync(parent_descriptor)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary.name, dir_fd=parent_descriptor)
            os.fsync(parent_descriptor)


def _publish_build_wake_marker_v1(
    operation_ref: str,
    *,
    state_root: Path,
    deployment_paths: DeploymentPathsV1,
    locked_parent_descriptor: int | None = None,
) -> None:
    """回执形成新代次并安排短间隔补偿；正常唤醒由本轮数据库事实在控制槽释放后触发。"""

    deployment_paths.require_unchanged()
    root = deployment_paths.host_path(state_root)
    path = _build_wake_marker_path_v1(root, operation_ref)
    with _locked_build_wake_root_v1(
        root, deployment_paths=deployment_paths, locked_parent_descriptor=locked_parent_descriptor,
    ) as parent_descriptor:
        try:
            generation, _ = _read_build_wake_marker_v1(
                path, operation_ref, parent_descriptor=parent_descriptor,
            )
        except FileNotFoundError:
            _task_files._publish_create_new_v1(
                path,
                _build_wake_marker_bytes_v1(operation_ref, 1, time.time_ns() + _BUILD_WAKE_RETRY_NS_V1),
                0o400,
                parent_descriptor=parent_descriptor,
            )
        else:
            if generation >= 2**53 - 1:
                raise LocalLauncherFailure("broker_build_wake_identity_invalid")
            _replace_build_wake_marker_v1(
                path,
                operation_ref,
                generation + 1,
                time.time_ns() + _BUILD_WAKE_RETRY_NS_V1,
                parent_descriptor=parent_descriptor,
            )


def read_build_wake_generation_v1(
    operation_ref: str,
    *,
    state_root: Path = _TASK_STATE_ROOT,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> int | None:
    """构建 invocation 冻结启动时可见的事件代次，不读取业务结果。"""

    deployment_paths.require_unchanged()
    root = deployment_paths.host_path(state_root)
    path = _build_wake_marker_path_v1(root, operation_ref)
    with _locked_build_wake_root_v1(root, deployment_paths=deployment_paths) as parent_descriptor:
        try:
            generation, _ = _read_build_wake_marker_v1(
                path, operation_ref, parent_descriptor=parent_descriptor,
            )
        except FileNotFoundError:
            return None
        return generation


def ack_build_wake_marker_v1(
    operation_ref: str,
    *,
    expected_generation: int | None,
    state_root: Path = _TASK_STATE_ROOT,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """仅删除当前 invocation 已见过的代次；新 receipt 事件留给下一轮。"""

    deployment_paths.require_unchanged()
    root = deployment_paths.host_path(state_root)
    path = _build_wake_marker_path_v1(root, operation_ref)
    with _locked_build_wake_root_v1(root, deployment_paths=deployment_paths) as parent_descriptor:
        try:
            generation, _ = _read_build_wake_marker_v1(
                path, operation_ref, parent_descriptor=parent_descriptor,
            )
        except FileNotFoundError:
            os.fsync(parent_descriptor)
            return
        if expected_generation != generation:
            return
        os.unlink(path.name, dir_fd=parent_descriptor)
        os.fsync(parent_descriptor)


def defer_build_wake_marker_v1(
    operation_ref: str,
    *,
    expected_generation: int | None,
    state_root: Path = _TASK_STATE_ROOT,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """身份与授权快照仍 pending 时延后旧代次；并发新 receipt 不受旧结果覆盖。"""

    deployment_paths.require_unchanged()
    root = deployment_paths.host_path(state_root)
    path = _build_wake_marker_path_v1(root, operation_ref)
    with _locked_build_wake_root_v1(root, deployment_paths=deployment_paths) as parent_descriptor:
        try:
            generation, _ = _read_build_wake_marker_v1(
                path, operation_ref, parent_descriptor=parent_descriptor,
            )
        except FileNotFoundError:
            return
        if expected_generation != generation:
            return
        _replace_build_wake_marker_v1(
            path,
            operation_ref,
            generation,
            time.time_ns() + _BUILD_WAKE_DEFER_NS_V1,
            parent_descriptor=parent_descriptor,
        )


def recover_build_wake_markers_v1(
    start_followup: Callable[[ManagementFollowUpV1], None],
    *,
    state_root: Path = _TASK_STATE_ROOT,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> tuple[str, ...]:
    """只重试到期的至多 32 个标记；待清理反馈后有界延后。"""

    deployment_paths.require_unchanged()
    root = deployment_paths.host_path(state_root)
    due: list[str] = []
    with _locked_build_wake_root_v1(root, deployment_paths=deployment_paths) as parent_descriptor:
        now_ns = time.time_ns()

        def due_candidates() -> Iterator[tuple[int, str]]:
            for name in os.listdir(parent_descriptor):
                path = root / name
                if path.name.endswith(_BUILD_WAKE_MARKER_SUFFIX_V1):
                    operation_ref = path.name.removesuffix(_BUILD_WAKE_MARKER_SUFFIX_V1)
                    _build_wake_marker_path_v1(root, operation_ref)
                    _, next_retry_at_ns = _read_build_wake_marker_v1(
                        path,
                        operation_ref,
                        parent_descriptor=parent_descriptor,
                    )
                    if next_retry_at_ns <= now_ns:
                        yield next_retry_at_ns, operation_ref

        for _, operation_ref in heapq.nsmallest(_BUILD_WAKE_SCAN_LIMIT_V1, due_candidates()):
            path = _build_wake_marker_path_v1(root, operation_ref)
            generation, _ = _read_build_wake_marker_v1(
                path, operation_ref, parent_descriptor=parent_descriptor,
            )
            _replace_build_wake_marker_v1(
                path,
                operation_ref,
                generation,
                now_ns + _BUILD_WAKE_RETRY_NS_V1,
                parent_descriptor=parent_descriptor,
            )
            due.append(operation_ref)
    failures: list[str] = []
    for operation_ref in due:
        try:
            start_followup(ManagementFollowUpV1(operation_ref, AdministrativeProcessingKindV1.BUILD))
        except LocalLauncherFailure:
            failures.append(operation_ref)
    return tuple(failures)
