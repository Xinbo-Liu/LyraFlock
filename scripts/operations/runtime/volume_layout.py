"""校验并初始化中立目录契约声明的 Linux 单实例宿主布局。

目录角色、相对路径、owner 与 Compose 挂载语义来自 ``agent_contracts.deployment.runtime_layout``。
无副作用目录描述符和锁验证由 ``app.filesystem`` 唯一实现；本 operations 模块独占目录及锁文件创建、
owner/mode 设置与 root CLI，避免正式 backend wheel 承载宿主初始化能力。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.runtime_layout import (
    CONTROL_GID,
    CONTROL_UID,
    LOCAL_CONTROL_PATH,
    OPERATION_LOCK_FILE_NAME,
    RUNTIME_DIRECTORY_MODE,
    RUNTIME_DIRECTORY_SPECS,
    RUNTIME_GID,
    RUNTIME_LOCK_FILE_MODE,
    RuntimeDirectorySpec,
)
from app.filesystem import runtime_volume_locks
from app.filesystem.posix_directories import (
    DirectoryBinding,
    OpenedDirectoryChain,
    RuntimeVolumeLayoutError,
    close_unique_fds,
    effective_uid,
    open_absolute_directory_chain,
    open_child_directory,
    open_instance_root,
    require_posix_directory_fd_support,
    validate_absolute_directory_path,
    validate_directory_binding,
    validate_directory_fd,
    validate_parent_directory_chain,
    validate_secure_directory_fd,
)
from scripts.common.cli_arguments import OperationsArgumentParser

__all__ = [
    "APPLY_CONFIRMATION",
    "RUNTIME_DIRECTORY_REQUIREMENTS",
    "RuntimeDirectoryRequirement",
    "build_parser",
    "initialize_operation_lock_file",
    "initialize_runtime_volume_layout",
    "main",
    "open_validated_runtime_directories",
    "runtime_directory_requirements",
    "validate_deployment_root_layout",
    "validate_runtime_volume_layout",
]

APPLY_CONFIRMATION: Final[str] = "INITIALIZE_RUNTIME_VOLUMES"


@dataclass(frozen=True)
class RuntimeDirectoryRequirement:
    """描述实例根相对目录的精确 owner 与权限要求。

    字段:
        relative_path（PurePosixPath）表示相对实例根的规范目录路径。
        owner_uid（int）和 owner_gid（int）表示必须精确匹配的数值 owner。
        mode（int）表示必须精确匹配的 POSIX 权限，默认读取中立运行布局合同。
    """

    relative_path: PurePosixPath
    owner_uid: int
    owner_gid: int
    mode: int = RUNTIME_DIRECTORY_MODE


def runtime_directory_requirements(
    specs: Sequence[RuntimeDirectorySpec] = RUNTIME_DIRECTORY_SPECS,
) -> tuple[RuntimeDirectoryRequirement, ...]:
    """把类型化目录合同投影为文件系统验证要求。

    参数:
        specs（Sequence[RuntimeDirectorySpec]）表示中央目录合同或测试注入的完整目录集合。

    返回:
        tuple[RuntimeDirectoryRequirement, ...]: 保持角色登记顺序的路径、owner 与中央 mode 要求。
    """

    return tuple(
        RuntimeDirectoryRequirement(
            spec.relative_path,
            spec.owner_uid,
            spec.owner_gid,
        )
        for spec in specs
    )


RUNTIME_DIRECTORY_REQUIREMENTS: Final[tuple[RuntimeDirectoryRequirement, ...]] = runtime_directory_requirements()


def validate_deployment_root_layout(
    source_root: Path,
    instance_root: Path,
    *,
    source_owner_uid: int = CONTROL_UID,
    source_owner_gid: int = CONTROL_GID,
    instance_owner_uid: int = CONTROL_UID,
    instance_owner_gid: int = CONTROL_GID,
) -> None:
    """验证显式源码根与稳定实例根是互不包含的安全物理目录。

    参数:
        source_root（Path）表示待发布源码的绝对规范目录。
        instance_root（Path）表示跨 release 保持稳定的绝对实例目录。
        source_owner_uid（int）表示源码根必须匹配的数值 UID。
        source_owner_gid（int）表示源码根必须匹配的数值 GID。
        instance_owner_uid（int）表示实例根必须匹配的数值 UID。
        instance_owner_gid（int）表示实例根必须匹配的数值 GID。
    """

    canonical_instance = validate_absolute_directory_path(instance_root, field="实例根")
    canonical_source = validate_absolute_directory_path(source_root, field="源码根")
    instance_chain = open_absolute_directory_chain(canonical_instance, public_ref="实例根")
    source_chain: OpenedDirectoryChain | None = None
    try:
        source_chain = open_absolute_directory_chain(canonical_source, public_ref="源码根")
        validate_secure_directory_fd(
            instance_chain.target_fd,
            public_ref="实例根",
            owner_uid=instance_owner_uid,
            owner_gid=instance_owner_gid,
        )
        validate_parent_directory_chain(instance_chain, trusted_owner_uid=instance_owner_uid)
        validate_secure_directory_fd(
            source_chain.target_fd,
            public_ref="源码根",
            owner_uid=source_owner_uid,
            owner_gid=source_owner_gid,
        )
        validate_parent_directory_chain(source_chain, trusted_owner_uid=source_owner_uid)
        _validate_independent_root_chains(source_chain, instance_chain)
        instance_chain.revalidate()
        source_chain.revalidate()
        validate_parent_directory_chain(instance_chain, trusted_owner_uid=instance_owner_uid)
        validate_parent_directory_chain(source_chain, trusted_owner_uid=source_owner_uid)
        validate_secure_directory_fd(
            instance_chain.target_fd,
            public_ref="实例根",
            owner_uid=instance_owner_uid,
            owner_gid=instance_owner_gid,
        )
        validate_secure_directory_fd(
            source_chain.target_fd,
            public_ref="源码根",
            owner_uid=source_owner_uid,
            owner_gid=source_owner_gid,
        )
        _validate_independent_root_chains(source_chain, instance_chain)
    except RuntimeVolumeLayoutError:
        raise
    except OSError as exc:
        raise RuntimeVolumeLayoutError("部署根不存在、不是目录、使用了链接或发生身份漂移") from exc
    finally:
        if source_chain is not None:
            source_chain.close()
        instance_chain.close()


def _validate_independent_root_chains(
    source_chain: OpenedDirectoryChain,
    instance_chain: OpenedDirectoryChain,
) -> None:
    """通过开放描述符身份验证源码根与实例根互不包含。"""

    source_target = os.fstat(source_chain.target_fd)
    instance_target = os.fstat(instance_chain.target_fd)
    source_identity = (source_target.st_dev, source_target.st_ino)
    instance_identity = (instance_target.st_dev, instance_target.st_ino)
    source_ancestors = _directory_chain_identities(source_chain)
    instance_ancestors = _directory_chain_identities(instance_chain)
    if source_identity in instance_ancestors or instance_identity in source_ancestors:
        raise RuntimeVolumeLayoutError("源码根与实例根必须是互不包含的独立受控目录")


def _directory_chain_identities(chain: OpenedDirectoryChain) -> set[tuple[int, int]]:
    """一次读取每个开放目录描述符并返回稳定设备号、inode 身份集合。"""

    identities: set[tuple[int, int]] = set()
    for binding in chain.bindings:
        metadata = os.fstat(binding.descriptor)
        identities.add((metadata.st_dev, metadata.st_ino))
    return identities


@contextmanager
def open_validated_runtime_directories(
    instance_root: Path,
    *,
    requirements: Sequence[RuntimeDirectoryRequirement] = RUNTIME_DIRECTORY_REQUIREMENTS,
    instance_owner_uid: int = CONTROL_UID,
    instance_owner_gid: int = CONTROL_GID,
) -> Iterator[dict[PurePosixPath, int]]:
    """在同一次安全遍历中验证并持有全部既有运行目录。

    参数:
        instance_root（Path）表示跨 release 保持稳定的绝对实例目录。
        requirements（Sequence[RuntimeDirectoryRequirement]）表示父级优先的目录合同。
        instance_owner_uid（int）表示实例根必须匹配的数值 UID。
        instance_owner_gid（int）表示实例根必须匹配的数值 GID。

    产出:
        dict[PurePosixPath, int]: 相对目录到开放描述符的映射；只在 ``with`` 块内有效。

    安全:
        进入和正常退出前都复核目录描述符、父级名称绑定、owner 与 mode，避免先校验路径再重开的窗口。
    """

    require_posix_directory_fd_support()
    normalized_requirements = _validated_requirements(requirements)
    root_chain = open_instance_root(
        instance_root,
        owner_uid=instance_owner_uid,
        owner_gid=instance_owner_gid,
    )
    opened: dict[PurePosixPath, int] = {PurePosixPath("."): root_chain.target_fd}
    bindings: list[DirectoryBinding] = []
    try:
        for requirement in normalized_requirements:
            parent_fd = opened.get(requirement.relative_path.parent)
            if parent_fd is None:
                raise RuntimeVolumeLayoutError("运行目录合同父级尚未验证")
            try:
                directory_fd = open_child_directory(parent_fd, requirement.relative_path.name)
            except OSError as exc:
                raise RuntimeVolumeLayoutError(
                    f"运行目录 {requirement.relative_path.as_posix()} 缺失、不是目录或使用了链接"
                ) from exc
            binding = _directory_binding(directory_fd, parent_fd, requirement)
            bindings.append(binding)
            opened[requirement.relative_path] = directory_fd
            validate_directory_binding(binding)
            _validate_requirement_fd(directory_fd, requirement)
        yield opened
        root_chain.revalidate()
        validate_parent_directory_chain(root_chain, trusted_owner_uid=instance_owner_uid)
        validate_secure_directory_fd(
            root_chain.target_fd,
            public_ref="实例根",
            owner_uid=instance_owner_uid,
            owner_gid=instance_owner_gid,
        )
        for binding, requirement in zip(bindings, normalized_requirements, strict=True):
            validate_directory_binding(binding)
            _validate_requirement_fd(binding.descriptor, requirement)
    finally:
        close_unique_fds(binding.descriptor for binding in reversed(bindings))
        root_chain.close()


def validate_runtime_volume_layout(
    instance_root: Path,
    *,
    requirements: Sequence[RuntimeDirectoryRequirement] = RUNTIME_DIRECTORY_REQUIREMENTS,
    instance_owner_uid: int = CONTROL_UID,
    instance_owner_gid: int = CONTROL_GID,
) -> None:
    """验证部署运行目录的物理身份、owner 与权限，不改变任何对象。

    参数:
        instance_root（Path）表示跨 release 保持稳定的绝对实例目录。
        requirements（Sequence[RuntimeDirectoryRequirement]）表示父级优先的目录合同。
        instance_owner_uid（int）表示实例根必须匹配的数值 UID。
        instance_owner_gid（int）表示实例根必须匹配的数值 GID。
    """

    with open_validated_runtime_directories(
        instance_root,
        requirements=requirements,
        instance_owner_uid=instance_owner_uid,
        instance_owner_gid=instance_owner_gid,
    ):
        pass


def initialize_runtime_volume_layout(
    instance_root: Path,
    *,
    requirements: Sequence[RuntimeDirectoryRequirement] = RUNTIME_DIRECTORY_REQUIREMENTS,
    require_root: bool = True,
    instance_owner_uid: int = CONTROL_UID,
    instance_owner_gid: int = CONTROL_GID,
) -> None:
    """只创建缺失目录并验证完整宿主运行布局。

    参数:
        instance_root（Path）表示跨 release 保持稳定的绝对实例目录。
        requirements（Sequence[RuntimeDirectoryRequirement]）表示父级优先的目录合同。
        require_root（bool）表示是否强制当前进程使用 root 有效身份。
        instance_owner_uid（int）表示实例根必须匹配的数值 UID。
        instance_owner_gid（int）表示实例根必须匹配的数值 GID。

    副作用:
        只创建缺失的合同目录，并在同一开放描述符上设置 owner、mode；既有错误对象不会被修复。
    """

    _require_runtime_volume_initialization_support()
    if require_root and effective_uid() != CONTROL_UID:
        raise RuntimeVolumeLayoutError("运行目录初始化必须由 root 执行")
    root_chain = open_instance_root(
        instance_root,
        owner_uid=instance_owner_uid,
        owner_gid=instance_owner_gid,
    )
    opened: dict[PurePosixPath, int] = {PurePosixPath("."): root_chain.target_fd}
    normalized_requirements = _validated_requirements(requirements)
    try:
        for requirement in normalized_requirements:
            parent_path = requirement.relative_path.parent
            parent_fd = opened.get(parent_path)
            if parent_fd is None:
                raise RuntimeVolumeLayoutError("运行目录合同父级顺序非法")
            name = requirement.relative_path.name
            try:
                directory_fd = open_child_directory(parent_fd, name)
            except FileNotFoundError:
                try:
                    os.mkdir(name, RUNTIME_DIRECTORY_MODE, dir_fd=parent_fd)
                    directory_fd = open_child_directory(parent_fd, name)
                    _change_fd_owner(directory_fd, requirement.owner_uid, requirement.owner_gid)
                    _change_fd_mode(directory_fd, requirement.mode)
                    os.fsync(parent_fd)
                except OSError as exc:
                    raise RuntimeVolumeLayoutError(
                        f"无法安全创建运行目录 {requirement.relative_path.as_posix()}"
                    ) from exc
            except OSError as exc:
                raise RuntimeVolumeLayoutError(
                    f"运行目录 {requirement.relative_path.as_posix()} 不是目录或使用了链接"
                ) from exc
            opened[requirement.relative_path] = directory_fd
            _validate_requirement_fd(directory_fd, requirement)
        root_chain.revalidate()
        validate_parent_directory_chain(root_chain, trusted_owner_uid=instance_owner_uid)
        validate_secure_directory_fd(
            root_chain.target_fd,
            public_ref="实例根",
            owner_uid=instance_owner_uid,
            owner_gid=instance_owner_gid,
        )
        for requirement in normalized_requirements:
            directory_fd = opened[requirement.relative_path]
            parent_fd = opened[requirement.relative_path.parent]
            validate_directory_binding(_directory_binding(directory_fd, parent_fd, requirement))
            _validate_requirement_fd(directory_fd, requirement)
    finally:
        close_unique_fds(
            descriptor for relative_path, descriptor in opened.items() if relative_path != PurePosixPath(".")
        )
        root_chain.close()


def initialize_operation_lock_file(
    instance_root: Path,
    *,
    control_owner_uid: int = CONTROL_UID,
    control_owner_gid: int = CONTROL_GID,
    lock_owner_uid: int = CONTROL_UID,
    lock_owner_gid: int = RUNTIME_GID,
    require_root: bool = True,
) -> None:
    """独占创建或验证 root 管理、运行组只读的全局运维锁。

    参数:
        instance_root（Path）表示包含 root-only 控制目录的稳定实例根。
        control_owner_uid（int）表示实例根与控制目录必须匹配的数值 UID。
        control_owner_gid（int）表示实例根与控制目录必须匹配的数值 GID。
        lock_owner_uid（int）表示锁文件必须匹配的数值 UID。
        lock_owner_gid（int）表示锁文件必须匹配的数值 GID。
        require_root（bool）表示是否强制当前进程使用 root 有效身份。
    """

    _require_runtime_volume_initialization_support()
    if require_root and effective_uid() != CONTROL_UID:
        raise RuntimeVolumeLayoutError("运维锁初始化必须由 root 执行")
    descriptor, created = _open_or_create_runtime_lock_file(
        instance_root,
        control_owner_uid=control_owner_uid,
        control_owner_gid=control_owner_gid,
    )
    try:
        if created:
            _change_fd_owner(descriptor, lock_owner_uid, lock_owner_gid)
            _change_fd_mode(descriptor, RUNTIME_LOCK_FILE_MODE)
            os.fsync(descriptor)
        runtime_volume_locks.validate_runtime_lock_descriptor(
            descriptor,
            owner_uid=lock_owner_uid,
            owner_gid=lock_owner_gid,
        )
    finally:
        os.close(descriptor)


def _open_or_create_runtime_lock_file(
    instance_root: Path,
    *,
    control_owner_uid: int,
    control_owner_gid: int,
) -> tuple[int, bool]:
    """通过既有安全控制目录以独占方式创建或打开全局运维锁。"""

    root_chain: OpenedDirectoryChain | None = None
    control_fd = -1
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        root_chain = open_instance_root(
            instance_root,
            owner_uid=control_owner_uid,
            owner_gid=control_owner_gid,
        )
        control_fd = open_child_directory(root_chain.target_fd, LOCAL_CONTROL_PATH)
        validate_directory_fd(
            control_fd,
            public_ref=f"运行目录 {LOCAL_CONTROL_PATH}",
            owner_uid=control_owner_uid,
            owner_gid=control_owner_gid,
            mode=RUNTIME_DIRECTORY_MODE,
        )
        try:
            descriptor = os.open(
                OPERATION_LOCK_FILE_NAME,
                flags | os.O_CREAT | os.O_EXCL,
                RUNTIME_LOCK_FILE_MODE,
                dir_fd=control_fd,
            )
            os.fsync(control_fd)
            return descriptor, True
        except FileExistsError:
            return os.open(OPERATION_LOCK_FILE_NAME, flags, dir_fd=control_fd), False
    except RuntimeVolumeLayoutError:
        raise
    except OSError as exc:
        raise RuntimeVolumeLayoutError("全局运维锁文件缺失或无法安全打开") from exc
    finally:
        if control_fd >= 0:
            with suppress(OSError):
                os.close(control_fd)
        if root_chain is not None:
            root_chain.close()


def _require_runtime_volume_initialization_support() -> None:
    """确认当前进程具备 operations 初始化使用的 POSIX 变更原语。"""

    require_posix_directory_fd_support()
    supports_dir_fd: Collection[object] = getattr(os, "supports_dir_fd", frozenset())
    if (
        os.mkdir not in supports_dir_fd
        or not callable(getattr(os, "fchown", None))
        or not callable(getattr(os, "fchmod", None))
    ):
        raise RuntimeVolumeLayoutError("当前平台缺少运行卷初始化所需的 POSIX 文件描述符能力")


def _change_fd_owner(descriptor: int, owner_uid: int, owner_gid: int) -> None:
    """通过已打开描述符设置数值 owner。"""

    changer = getattr(os, "fchown", None)
    if not callable(changer):
        raise RuntimeVolumeLayoutError("当前平台缺少文件描述符所有权设置能力")
    changer(descriptor, owner_uid, owner_gid)


def _change_fd_mode(descriptor: int, mode: int) -> None:
    """通过已打开描述符设置精确 POSIX 权限。"""

    changer = getattr(os, "fchmod", None)
    if not callable(changer):
        raise RuntimeVolumeLayoutError("当前平台缺少文件描述符权限设置能力")
    changer(descriptor, mode)


def _directory_binding(
    descriptor: int,
    parent_descriptor: int,
    requirement: RuntimeDirectoryRequirement,
) -> DirectoryBinding:
    """构造一个带稳定相对引用的运行目录绑定。"""

    return DirectoryBinding(
        descriptor=descriptor,
        parent_descriptor=parent_descriptor,
        entry_name=requirement.relative_path.name,
        public_ref=f"运行目录 {requirement.relative_path.as_posix()}",
    )


def _validate_requirement_fd(descriptor: int, requirement: RuntimeDirectoryRequirement) -> None:
    """把运行目录要求投影到共享的描述符属性验证入口。"""

    validate_directory_fd(
        descriptor,
        public_ref=f"运行目录 {requirement.relative_path.as_posix()}",
        owner_uid=requirement.owner_uid,
        owner_gid=requirement.owner_gid,
        mode=requirement.mode,
    )


def _validated_requirements(
    requirements: Sequence[RuntimeDirectoryRequirement],
) -> tuple[RuntimeDirectoryRequirement, ...]:
    """校验并按调用方声明顺序返回父级优先的目录要求。"""

    normalized = tuple(requirements)
    seen: set[PurePosixPath] = set()
    for requirement in normalized:
        if not isinstance(requirement, RuntimeDirectoryRequirement):
            raise RuntimeVolumeLayoutError("运行目录合同类型非法")
        path = requirement.relative_path
        if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts) or path in seen:
            raise RuntimeVolumeLayoutError("运行目录合同路径非法或重复")
        if (
            requirement.owner_uid < 0
            or requirement.owner_gid < 0
            or requirement.mode < 0
            or requirement.mode > 0o777
            or requirement.mode & 0o022
            or requirement.mode & 0o700 != 0o700
        ):
            raise RuntimeVolumeLayoutError("运行目录合同身份或权限非法")
        if len(path.parts) > 1 and path.parent not in seen:
            raise RuntimeVolumeLayoutError("运行目录合同必须先声明父目录")
        seen.add(path)
    return normalized


def build_parser() -> argparse.ArgumentParser:
    """构造运行目录检查与显式初始化命令参数。

    返回:
        argparse.ArgumentParser: 只读检查与显式确认初始化共用的参数解析器。
    """

    parser = OperationsArgumentParser(description="检查或初始化 Linux 单机部署宿主运行目录")
    parser.add_argument("--source-root", type=Path, required=True, help="待发布源码根绝对规范路径")
    parser.add_argument("--instance-root", type=Path, required=True, help="跨 release 稳定实例根绝对路径")
    parser.add_argument("--apply", action="store_true", help="创建缺失目录；不修复任何既有对象")
    parser.add_argument("--confirm", default="", help=f"修改确认词：{APPLY_CONFIRMATION}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """执行只读检查或经过固定确认词授权的 root 初始化。

    参数:
        argv（Sequence[str] | None）表示显式参数序列；为空时读取当前进程参数。

    返回:
        int: 成功返回 0，合同或初始化失败返回 2。
    """

    args = build_parser().parse_args(argv)
    try:
        if args.apply:
            if args.confirm != APPLY_CONFIRMATION:
                raise RuntimeVolumeLayoutError("修改类操作必须提供固定确认词")
            validate_deployment_root_layout(args.source_root, args.instance_root)
            initialize_runtime_volume_layout(args.instance_root)
            initialize_operation_lock_file(args.instance_root)
            action = "initialized"
        else:
            if args.confirm:
                raise RuntimeVolumeLayoutError("只读检查不得提供确认词")
            validate_deployment_root_layout(args.source_root, args.instance_root)
            validate_runtime_volume_layout(args.instance_root)
            runtime_volume_locks.validate_operation_lock_file(args.instance_root)
            action = "validated"
    except RuntimeVolumeLayoutError as exc:
        print(json.dumps({"success": False, "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"success": True, "action": action}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
