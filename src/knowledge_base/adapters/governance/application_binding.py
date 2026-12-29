"""沿批准运行根的稳定描述符读取应用安装、原代次状态及唯一运维锁。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    WorkbenchContainerBindingV1,
    parse_container_application_binding_v1,
)
from agent_contracts.deployment.native_application import NativeApplicationRuntimeBindingV1
from agent_contracts.deployment.runtime_layout import (
    CONTROL_GID,
    CONTROL_UID,
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    LOCAL_CONTROL_PATH,
    OPERATION_LOCK_FILE_NAME,
    RUNTIME_DIRECTORY_MODE,
    RUNTIME_GID,
    RUNTIME_LOCK_FILE_MODE,
    RUNTIME_UID,
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_MAX_BYTES,
    StorageGenerationBindingProjection,
)
from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1, read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1


@dataclass(frozen=True, slots=True)
class NativeApplicationStorageIdentityV1:
    """原生应用安装记录中的存储代次与实例引用。"""

    generation_ref: str
    instance_ref: str


@dataclass(frozen=True, slots=True)
class BoundApplicationRuntimeV1:
    """在调用方持有目录上下文期间提供固定实例路径与实际卷、锁身份。"""

    installation: ContainerApplicationRuntimeBindingV4 | WorkbenchContainerBindingV1 | NativeApplicationRuntimeBindingV1
    generation: StorageGenerationBindingProjection | NativeApplicationStorageIdentityV1
    volume_path: Path
    operation_lock_path: Path
    volume_device: int
    volume_inode: int
    lock_device: int
    lock_inode: int
    upload_path: Path | None = None
    upload_device: int | None = None
    upload_inode: int | None = None

    @property
    def execution_identity(self) -> tuple[int, int]:
        """维护任务使用安装账户；容器应用沿用正式运行卷账户。"""
        if isinstance(self.installation, NativeApplicationRuntimeBindingV1):
            service = self.installation.services[0]
            return service.uid, service.gid
        return RUNTIME_UID, RUNTIME_GID

    @property
    def installation_digest(self) -> str:
        """返回当前原安装记录摘要，不代替实际服务和文件回读。

        返回:
            str: 规范安装字节的 SHA-256。
        """
        return "sha256:" + hashlib.sha256(self.installation.canonical_bytes()).hexdigest()


@contextmanager
def open_application_runtime_binding_v1(
    deployment_paths: DeploymentPathsV1,
) -> Iterator[BoundApplicationRuntimeV1]:
    """持续持有本 run 的应用父链，退出时重核原安装、状态、目录及空锁身份。

    参数:
        deployment_paths（DeploymentPathsV1）表示已经批准且仍持稳定 run 描述符的隔离部署。

    产出:
        BoundApplicationRuntimeV1: 仅在上下文期间有效的固定实例绑定；不创建或修改任何文件。
    """
    if deployment_paths.run_directory is None:
        raise ValueError("application_runtime_run_capability_missing")
    with ExitStack() as resources:
        tracked: list[tuple[int, str, int, os.stat_result]] = []
        record_parent, record_leaf = resources.enter_context(
            deployment_paths.open_host_parent(Path(KNOWLEDGE_APPLICATION_BINDING_PATH))
        )
        record = _open_member(resources, tracked, record_parent, record_leaf, directory=False)
        _require_regular(record, owners=frozenset({(CONTROL_UID, CONTROL_GID)}), mode=0o444)
        raw = _read_small_file(record, 16_384)
        document = decode_canonical_json_object_v1(raw, field_name="application runtime binding")
        if document.get("runtime_kind") == "systemd":
            native = NativeApplicationRuntimeBindingV1.from_object(document)
            if native.deployment_run_ref != deployment_paths.run_ref:
                raise ValueError("application_runtime_run_mismatch")
            try:
                with _open_native_application_v1(native, resources, tracked) as bound:
                    yield bound
            finally:
                deployment_paths.require_unchanged()
                _require_tracked_members_unchanged(tracked)
            return
        installation = parse_container_application_binding_v1(document)
        if installation.deployment_run_ref != deployment_paths.run_ref:
            raise ValueError("application_runtime_run_mismatch")
        root = Path(installation.application_root)
        approved = deployment_paths.approved_root
        parent, leaf = resources.enter_context(open_trusted_root_parent_v1(
            root, approved_root=approved if approved is not None and root.is_relative_to(approved.path) else None,
        ))
        application = _open_member(resources, tracked, parent.descriptor, leaf, directory=True)
        state_path = (Path(installation.generation_state_file) if isinstance(installation, WorkbenchContainerBindingV1)
                      else root / STORAGE_GENERATION_CONTROL_PATH / STORAGE_GENERATION_STATE_FILE_NAME)
        def parent_of(path: Path) -> int:
            return _open_directories(resources, tracked, application, path.parent.relative_to(root).parts)

        state_file = _open_member(resources, tracked, parent_of(state_path), state_path.name, directory=False)
        _require_regular(state_file, owners=frozenset({(CONTROL_UID, CONTROL_GID)}), mode=0o600)
        generation = installation.require_storage_state(
            _read_small_file(state_file, STORAGE_GENERATION_STATE_MAX_BYTES)
        )
        volume_parts = PurePosixPath(installation.state_root).relative_to(
            PurePosixPath(installation.application_root)
        ).parts
        volume = _open_directories(resources, tracked, application, volume_parts)
        volume_info = os.fstat(volume)
        if (volume_info.st_uid, volume_info.st_gid, stat.S_IMODE(volume_info.st_mode)) != (
            RUNTIME_UID,
            RUNTIME_GID,
            RUNTIME_DIRECTORY_MODE,
        ):
            raise ValueError("application_storage_volume_identity_invalid")
        lock_path = (Path(installation.operation_lock_path) if isinstance(installation, WorkbenchContainerBindingV1)
                     else root / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME)
        lock = _open_member(resources, tracked, parent_of(lock_path), lock_path.name, directory=False)
        _require_regular(
            lock,
            owners=frozenset({(CONTROL_UID, RUNTIME_GID)}),
            mode=RUNTIME_LOCK_FILE_MODE,
        )
        lock_info = os.fstat(lock)
        if lock_info.st_size != 0:
            raise ValueError("application_operation_lock_not_empty")
        upload_path, upload_info = None, None
        helper_snapshot = None
        if isinstance(installation, WorkbenchContainerBindingV1):
            upload_path = Path(installation.upload_root)
            upload = _open_directories(resources, tracked, application, upload_path.relative_to(root).parts)
            upload_info = os.fstat(upload)
            if (upload_info.st_uid, upload_info.st_gid, stat.S_IMODE(upload_info.st_mode)) != (
                RUNTIME_UID, RUNTIME_GID, RUNTIME_DIRECTORY_MODE,
            ):
                raise ValueError("application_upload_volume_identity_invalid")
        else:
            helper = Path(installation.control_helper)
            helper_snapshot = (helper, helper.stat(follow_symlinks=False))
            helper_bytes = read_trusted_root_regular_v1(helper, mode=0o750, maximum_bytes=16_384)
            if "sha256:" + hashlib.sha256(helper_bytes).hexdigest() != installation.control_helper_digest:
                raise ValueError("application_maintenance_helper_changed")
        try:
            yield BoundApplicationRuntimeV1(
                installation=installation,
                generation=generation,
                volume_path=root.joinpath(*volume_parts),
                operation_lock_path=lock_path,
                volume_device=volume_info.st_dev,
                volume_inode=volume_info.st_ino,
                lock_device=lock_info.st_dev,
                lock_inode=lock_info.st_ino,
                upload_path=upload_path,
                upload_device=upload_info.st_dev if upload_info is not None else None,
                upload_inode=upload_info.st_ino if upload_info is not None else None,
            )
        finally:
            # 调用方失败仍要检查原绑定；换绑不能被普通维护异常掩盖。
            deployment_paths.require_unchanged()
            _require_tracked_members_unchanged(tracked)
            if helper_snapshot and not same_file_snapshot_v1(
                helper_snapshot[1], helper_snapshot[0].stat(follow_symlinks=False),
            ):
                raise ValueError("application_maintenance_helper_changed")


def _require_tracked_members_unchanged(tracked: list[tuple[int, str, int, os.stat_result]]) -> None:
    """两种运行形态都在退出时核原名字、inode、权限及只读文件字节身份。"""
    for parent, name, descriptor, before in tracked:
        actual = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (not os.path.samestat(before, actual) or not os.path.samestat(actual, named)
                or (actual.st_mode, actual.st_uid, actual.st_gid) != (before.st_mode, before.st_uid, before.st_gid)
                or (named.st_mode, named.st_uid, named.st_gid) != (before.st_mode, before.st_uid, before.st_gid)
                or (stat.S_ISREG(before.st_mode) and not same_file_snapshot_v1(before, actual))):
            raise ValueError("application_runtime_binding_changed")


@contextmanager
def _open_native_application_v1(
    installation: NativeApplicationRuntimeBindingV1, resources: ExitStack,
    tracked: list[tuple[int, str, int, os.stat_result]],
) -> Iterator[BoundApplicationRuntimeV1]:
    """持有安装声明中的原目录和锁，允许的非 root 所有者仅为实际应用账户。"""
    uid, gid = installation.services[0].uid, installation.services[0].gid

    def directory(path: str) -> int:
        """从根目录逐段打开，不跟随链接，不用调用方提供的备用路径。"""
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        resources.callback(os.close, descriptor)
        for part in PurePosixPath(path).parts[1:]:
            descriptor = _open_member(resources, tracked, descriptor, part, directory=True,
                                      directory_owners=frozenset({(0, 0), (uid, gid)}))
        return descriptor

    volume = directory(installation.state_root)
    upload = directory(installation.upload_root)
    for descriptor in (volume, upload):
        value = os.fstat(descriptor)
        if (value.st_uid, value.st_gid, stat.S_IMODE(value.st_mode)) != (uid, gid, 0o700):
            raise ValueError("native_application_directory_identity_invalid")
    lock_path = Path(installation.operation_lock_path)
    lock_parent = directory(str(lock_path.parent))
    lock = _open_member(resources, tracked, lock_parent, lock_path.name, directory=False)
    _require_regular(lock, owners=frozenset({(0, gid)}), mode=RUNTIME_LOCK_FILE_MODE)
    if os.fstat(lock).st_size != 0:
        raise ValueError("application_operation_lock_not_empty")
    assets = (*installation.configuration_files,
              *((service.unit_file, service.unit_digest) for service in installation.services),
              (installation.control_helper, installation.control_helper_digest))
    snapshots: list[tuple[Path, os.stat_result]] = []
    for filename, digest in assets:
        path = Path(filename)
        before = path.stat(follow_symlinks=False)
        mode = stat.S_IMODE(before.st_mode)
        if mode not in {0o400, 0o600, 0o644, 0o750}:
            raise ValueError("native_application_asset_mode_invalid")
        raw = read_trusted_root_regular_v1(path, mode=mode, maximum_bytes=1_048_576)
        if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("native_application_configuration_changed")
        snapshots.append((path, before))
    actual, lock_info = os.fstat(volume), os.fstat(lock)
    try:
        yield BoundApplicationRuntimeV1(
            installation,
            NativeApplicationStorageIdentityV1(installation.storage_generation, installation.storage_instance),
            Path(installation.state_root), lock_path, actual.st_dev, actual.st_ino, lock_info.st_dev, lock_info.st_ino,
            Path(installation.upload_root), os.fstat(upload).st_dev, os.fstat(upload).st_ino,
        )
    finally:
        for path, before in snapshots:
            if not same_file_snapshot_v1(before, path.stat(follow_symlinks=False)):
                raise ValueError("native_application_configuration_changed")


def _open_member(
    resources: ExitStack,
    tracked: list[tuple[int, str, int, os.stat_result]],
    parent: int,
    name: str,
    *,
    directory: bool,
    directory_owners: frozenset[tuple[int, int]] | None = None,
) -> int:
    """在取得第一个描述符时即登记关闭，并在访问成员前核对名字与 inode。"""
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    descriptor = os.open(name, flags, dir_fd=parent)
    resources.callback(os.close, descriptor)
    actual = os.fstat(descriptor)
    if not os.path.samestat(named, actual):
        raise ValueError("application_runtime_member_rebound")
    if directory and (
        not stat.S_ISDIR(actual.st_mode)
        or (actual.st_uid, actual.st_gid) not in (
            directory_owners if directory_owners is not None
            else frozenset((uid, gid) for uid in (CONTROL_UID, RUNTIME_UID) for gid in (CONTROL_GID, RUNTIME_GID))
        )
        or actual.st_mode & 0o7022
    ):
        raise ValueError("application_runtime_directory_invalid")
    tracked.append((parent, name, descriptor, actual))
    return descriptor


def _open_directories(
    resources: ExitStack,
    tracked: list[tuple[int, str, int, os.stat_result]],
    parent: int,
    parts: tuple[str, ...],
) -> int:
    """只消费现存储常量及已验证代次引用，不从业务请求取得路径组件。"""
    for part in parts:
        parent = _open_member(resources, tracked, parent, part, directory=True)
    return parent


def _require_regular(descriptor: int, *, owners: frozenset[tuple[int, int]], mode: int) -> None:
    """要求已打开成员为单链普通文件并符合其原部署 owner/mode。"""
    value = os.fstat(descriptor)
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or (value.st_uid, value.st_gid) not in owners
        or stat.S_IMODE(value.st_mode) != mode
    ):
        raise ValueError("application_runtime_file_identity_invalid")


def _read_small_file(descriptor: int, limit: int) -> bytes:
    """有界读完已核普通文件，并在解析前检查同一打开文件没有变化。"""
    before = os.fstat(descriptor)
    if not 0 < before.st_size <= limit:
        raise ValueError("application_runtime_file_size_invalid")
    raw = bytearray()
    while len(raw) <= before.st_size:
        chunk = os.read(descriptor, before.st_size + 1 - len(raw))
        if not chunk:
            break
        raw.extend(chunk)
    if len(raw) != before.st_size or not same_file_snapshot_v1(before, os.fstat(descriptor)):
        raise ValueError("application_runtime_file_changed")
    return bytes(raw)
