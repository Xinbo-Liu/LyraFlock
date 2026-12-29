"""以 POSIX 目录句柄安全发现并流式读取不可变资料导入包。"""

from __future__ import annotations

import os
import stat
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Final

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_INBOX_ROOT_PATH
from host_filesystem.file_identity import is_host_absolute_path_v1
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.import_processing.imports import (
    PREPARED_SOURCE_FILENAMES,
    ImmutableImportPackageV1,
    ImportObjectV1,
)
from knowledge_base.ports.imports import (
    ImportInboxPort,
    ImportPackageHandlePort,
    StableObjectReaderPort,
)

__all__ = ["ImportInboxFilesystemError", "PosixImportInbox"]

_INBOX_ROOT: Final[Path] = Path(KNOWLEDGE_INBOX_ROOT_PATH)
_MANIFEST_NAME: Final[str] = "manifest.json"
_MANIFEST_MAXIMUM_BYTES: Final[int] = 16_777_216
_READ_CHUNK_BYTES: Final[int] = 1_048_576
_OPEN_DIRECTORY_FLAGS: Final[int] = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
_OPEN_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_OPEN_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_OPEN_NONBLOCK: Final[int] = int(getattr(os, "O_NONBLOCK", 0))


class ImportInboxFilesystemError(RuntimeError):
    """固定导入箱无法证明目录、文件或字节身份。"""


@dataclass(frozen=True, slots=True)
class _FileIdentityV1:
    """一次 fstat/lstat 所见的不可换绑 POSIX 身份。"""

    device: int
    inode: int
    mode: int
    owner_uid: int
    owner_gid: int
    link_count: int
    size_bytes: int
    modified_ns: int
    changed_ns: int
    allocated_blocks: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> _FileIdentityV1:
        """复制所有用于前后比较的内核字段。"""

        return cls(
            device=value.st_dev,
            inode=value.st_ino,
            mode=value.st_mode,
            owner_uid=value.st_uid,
            owner_gid=value.st_gid,
            link_count=value.st_nlink,
            size_bytes=value.st_size,
            modified_ns=value.st_mtime_ns,
            changed_ns=value.st_ctime_ns,
            allocated_blocks=int(getattr(value, "st_blocks", 0)),
        )


class PosixImportInbox(ImportInboxPort):
    """从固定导入箱发现不可变包，并在上传发布事务内清理已核实的工作台副本。"""

    def __init__(self, *, root: Path = _INBOX_ROOT) -> None:
        """绑定部署注入的固定绝对根；业务请求不能覆盖此路径。

        参数:
            root（Path）表示部署挂载且只允许按稳定目录句柄访问的 POSIX 绝对导入箱根。
        """

        if not isinstance(root, Path) or not is_host_absolute_path_v1(root):
            raise ImportInboxFilesystemError("import_inbox_root_invalid")
        self._root = root

    def resolve_unique_package_ref(self, *, space_ref: str, manifest_digest: str) -> str:
        """供宿主在 Docker create 前解析唯一包引用并完成同一树身份验证。

        参数:
            space_ref（str）表示数据库操作绑定的知识空间 UUIDv7。
            manifest_digest（str）表示数据库操作绑定的导入清单 SHA-256。

        返回:
            str: 导入箱内唯一匹配且完整目录树已复核未变化的包 UUIDv7。
        """

        with self.open_unique_package(
            space_ref=space_ref,
            manifest_digest=manifest_digest,
        ) as handle:
            handle.verify_tree_unchanged()
            return handle.package.package_ref

    def maintain_workbench_copies(
        self,
        *,
        space_ref: str,
        source_ref: str | None = None,
        source_version_ref: str | None = None,
        observation_only: bool,
        preserved_package_refs: frozenset[str] = frozenset(),
    ) -> None:
        """按封存清单的空间和来源身份清理包；观察者独立确认原目标已消失。

        调用方持安装共享运行租约及上传发布事务；只枚举已封存的包清单，
        完整包先核正文 SHA-256；只允许原义务续接正文已消失而清单仍完整的单文件包。
        """

        _require_posix_openat_support()
        if os.geteuid() != 0:
            raise ImportInboxFilesystemError("import_maintenance_requires_root")
        _require_uuidv7(space_ref, field_name="space_ref")
        if source_ref is not None:
            _require_uuidv7(source_ref, field_name="source_ref")
        if source_version_ref is not None:
            _require_uuidv7(source_version_ref, field_name="source_version_ref")
        if (source_ref is not None and source_version_ref is not None) or type(observation_only) is not bool:
            raise ImportInboxFilesystemError("import_maintenance_scope_invalid")

        targets = self._workbench_copy_targets(
            space_ref=space_ref,
            source_ref=source_ref,
            source_version_ref=source_version_ref,
            preserved_package_refs=preserved_package_refs,
        )
        if observation_only:
            if targets:
                raise ImportInboxFilesystemError("import_maintenance_target_remaining")
            return
        if not targets:
            return
        for package_ref, manifest_digest in targets:
            if self._resume_manifest_only_workbench_copy(
                package_ref=package_ref, space_ref=space_ref, manifest_digest=manifest_digest,
            ):
                continue
            with self._open_bound_package(
                package_ref=package_ref, space_ref=space_ref, manifest_digest=manifest_digest,
            ) as handle:
                item = handle.package.objects[0]
                with handle.open_object(item):
                    handle.verify_tree_unchanged()
                _delete_verified_workbench_copy(self._root, handle)
        if self._workbench_copy_targets(
            space_ref=space_ref,
            source_ref=source_ref,
            source_version_ref=source_version_ref,
            preserved_package_refs=preserved_package_refs,
        ):
            raise ImportInboxFilesystemError("import_maintenance_target_remaining")

    def _workbench_copy_targets(
        self,
        *,
        space_ref: str,
        source_ref: str | None,
        source_version_ref: str | None,
        preserved_package_refs: frozenset[str] = frozenset(),
    ) -> list[tuple[str, str]]:
        """从包的规范清单确定目标；上传暂存行消失后仍能按原身份重试。"""

        root_descriptor = _open_absolute_directory(self._root)
        try:
            root_identity = _require_directory_identity(os.fstat(root_descriptor), field_name="inbox root")
            if root_identity.owner_uid != 0:
                raise ImportInboxFilesystemError("import_maintenance_root_owner_invalid")
            _require_not_group_or_world_writable(root_identity, field_name="inbox root")
            targets: list[tuple[str, str]] = []
            for child_name in _list_directory_names(root_descriptor, field_name="inbox root"):
                if child_name == ".staging":
                    staged_descriptor = _open_child_directory(root_descriptor, child_name)
                    try:
                        staged = os.fstat(staged_descriptor)
                        if (not stat.S_ISDIR(staged.st_mode) or staged.st_uid != 0
                                or stat.S_IMODE(staged.st_mode) != 0o700):
                            raise ImportInboxFilesystemError("import_staging_directory_invalid")
                        if os.listdir(staged_descriptor):
                            raise ImportInboxFilesystemError("import_staging_not_empty")
                    finally:
                        os.close(staged_descriptor)
                    continue
                _require_uuidv7(child_name, field_name="inbox package directory")
                child_descriptor = _open_child_directory(root_descriptor, child_name)
                try:
                    child_identity = _require_directory_identity(
                        os.fstat(child_descriptor), field_name=f"inbox package {child_name}",
                    )
                    if child_identity.owner_uid != 0:
                        raise ImportInboxFilesystemError("import_maintenance_package_owner_invalid")
                    _require_not_group_or_world_writable(child_identity, field_name=f"inbox package {child_name}")
                    package = ImmutableImportPackageV1.from_canonical_bytes(_read_stable_manifest(child_descriptor))
                    if package.package_ref != child_name:
                        raise ImportInboxFilesystemError("import_package_directory_identity_mismatch")
                    if package.package_ref in preserved_package_refs:
                        continue
                    matching = package.space_ref == space_ref and any(
                        (source_ref is None or item.source_ref == source_ref)
                        and (source_version_ref is None or item.source_version_ref == source_version_ref)
                        for item in package.objects
                    )
                    if matching:
                        if (package.producer_identity_source != "workbench" or len(package.objects) != 1
                                or package.objects[0].relative_path not in PREPARED_SOURCE_FILENAMES):
                            raise ImportInboxFilesystemError("import_maintenance_package_scope_unsupported")
                        targets.append((child_name, package.manifest_digest))
                finally:
                    os.close(child_descriptor)
            if not os.path.samestat(os.fstat(root_descriptor), self._root.stat(follow_symlinks=False)):
                raise ImportInboxFilesystemError("import_inbox_root_identity_changed")
            return targets
        finally:
            os.close(root_descriptor)

    def _resume_manifest_only_workbench_copy(
        self, *, package_ref: str, space_ref: str, manifest_digest: str,
    ) -> bool:
        """只续接正文已消失、规范清单仍完整的同一工作台包删除。"""

        _require_maintenance_dir_fd_support()
        root_descriptor = _open_absolute_directory(self._root)
        child_descriptor = -1
        try:
            root_identity = _require_directory_identity(os.fstat(root_descriptor), field_name="inbox root")
            if root_identity.owner_uid != 0:
                raise ImportInboxFilesystemError("import_maintenance_root_owner_invalid")
            _require_not_group_or_world_writable(root_identity, field_name="inbox root")
            child_descriptor = _open_child_directory(root_descriptor, package_ref)
            package_identity = _require_directory_identity(
                os.fstat(child_descriptor), field_name="inbox package",
            )
            manifest_bytes = _read_stable_manifest(child_descriptor)
            package = ImmutableImportPackageV1.from_canonical_bytes(manifest_bytes)
            if (package.package_ref, package.space_ref, package.manifest_digest) != (
                package_ref, space_ref, manifest_digest,
            ):
                raise ImportInboxFilesystemError("import_maintenance_package_identity_changed")
            if (package.producer_identity_source != "workbench" or len(package.objects) != 1
                    or package.objects[0].relative_path not in PREPARED_SOURCE_FILENAMES):
                raise ImportInboxFilesystemError("import_maintenance_package_scope_unsupported")
            names = _list_directory_names(child_descriptor, field_name="inbox package")
            if names != [_MANIFEST_NAME]:
                return False
            if package_identity.owner_uid != 0 or stat.S_IMODE(package_identity.mode) != 0o750:
                raise ImportInboxFilesystemError("import_maintenance_package_owner_invalid")
            manifest_identity = _require_regular_file_identity(
                os.stat(_MANIFEST_NAME, dir_fd=child_descriptor, follow_symlinks=False),
                field_name="manifest.json", require_single_link=True,
            )
            if manifest_identity.owner_uid != 0 or stat.S_IMODE(manifest_identity.mode) != 0o440:
                raise ImportInboxFilesystemError("import_maintenance_package_owner_invalid")
            try:
                os.stat(package.objects[0].relative_path, dir_fd=child_descriptor, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ImportInboxFilesystemError("import_maintenance_object_still_present")
            if (_FileIdentityV1.from_stat(os.stat(
                    package_ref, dir_fd=root_descriptor, follow_symlinks=False,
                )) != package_identity
                    or _read_stable_manifest(child_descriptor) != manifest_bytes
                    or _require_directory_identity(
                        os.fstat(root_descriptor), field_name="inbox root",
                    ) != root_identity):
                raise ImportInboxFilesystemError("import_maintenance_package_identity_changed")
            _remove_bound_manifest_and_directory(
                root_descriptor=root_descriptor, package_descriptor=child_descriptor,
                package_ref=package_ref, package_identity=package_identity, manifest_identity=manifest_identity,
            )
            return True
        finally:
            if child_descriptor >= 0:
                os.close(child_descriptor)
            os.close(root_descriptor)

    @contextmanager
    def _open_bound_package(
        self, *, package_ref: str, space_ref: str, manifest_digest: str,
    ) -> Iterator[_PosixImportPackageHandle]:
        """发现阶段已知目录与摘要时只打开该包，不再次枚举无关来源。"""

        root_descriptor = _open_absolute_directory(self._root)
        child_descriptor = -1
        try:
            root_identity = _require_directory_identity(os.fstat(root_descriptor), field_name="inbox root")
            if root_identity.owner_uid != 0:
                raise ImportInboxFilesystemError("import_maintenance_root_owner_invalid")
            _require_not_group_or_world_writable(root_identity, field_name="inbox root")
            child_descriptor = _open_child_directory(root_descriptor, package_ref)
            package = ImmutableImportPackageV1.from_canonical_bytes(_read_stable_manifest(child_descriptor))
            if (package.package_ref, package.space_ref, package.manifest_digest) != (
                package_ref, space_ref, manifest_digest,
            ):
                raise ImportInboxFilesystemError("import_maintenance_package_identity_changed")
            handle = _PosixImportPackageHandle(
                package_descriptor=child_descriptor, package=package,
            )
            child_descriptor = -1
            try:
                if _require_directory_identity(os.fstat(root_descriptor), field_name="inbox root") != root_identity:
                    raise ImportInboxFilesystemError("import_inbox_root_identity_changed")
                yield handle
            finally:
                handle.close()
        finally:
            if child_descriptor >= 0:
                os.close(child_descriptor)
            os.close(root_descriptor)

    @contextmanager
    def open_unique_package(
        self,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> Iterator[ImportPackageHandlePort]:
        """逐目录稳定读取 manifest，要求空间和摘要恰好命中一个候选。

        参数:
            space_ref（str）表示待打开包必须声明的知识空间 UUIDv7。
            manifest_digest（str）表示待打开包规范清单必须匹配的带前缀 SHA-256。

        产出:
            ImportPackageHandlePort: 仅产生一个保持包目录打开且支持树身份复核的只读句柄。
        """

        _require_posix_openat_support()
        _require_uuidv7(space_ref, field_name="space_ref")
        _require_digest(manifest_digest, field_name="manifest_digest")
        root_descriptor = _open_absolute_directory(self._root)
        selected_descriptor: int | None = None
        matched_descriptors: set[int] = set()
        try:
            root_identity = _require_directory_identity(os.fstat(root_descriptor), field_name="inbox root")
            _require_not_group_or_world_writable(root_identity, field_name="inbox root")
            matches: list[tuple[int, ImmutableImportPackageV1]] = []
            for child_name in _list_directory_names(root_descriptor, field_name="inbox root"):
                if child_name == ".staging":
                    staged = os.stat(child_name, dir_fd=root_descriptor, follow_symlinks=False)
                    if (not stat.S_ISDIR(staged.st_mode) or staged.st_uid != root_identity.owner_uid
                            or stat.S_IMODE(staged.st_mode) != 0o700):
                        raise ImportInboxFilesystemError("import_staging_directory_invalid")
                    continue
                _require_uuidv7(child_name, field_name="inbox package directory")
                child_descriptor = _open_child_directory(root_descriptor, child_name)
                keep_descriptor = False
                try:
                    child_identity = _require_directory_identity(
                        os.fstat(child_descriptor),
                        field_name=f"inbox package {child_name}",
                    )
                    _require_not_group_or_world_writable(
                        child_identity,
                        field_name=f"inbox package {child_name}",
                    )
                    manifest_bytes = _read_stable_manifest(child_descriptor)
                    package = ImmutableImportPackageV1.from_canonical_bytes(manifest_bytes)
                    if package.package_ref != child_name:
                        raise ImportInboxFilesystemError("import_package_directory_identity_mismatch")
                    if package.space_ref == space_ref and package.manifest_digest == manifest_digest:
                        matches.append((child_descriptor, package))
                        matched_descriptors.add(child_descriptor)
                        keep_descriptor = True
                except ImportInboxFilesystemError:
                    raise
                except (OSError, ValueError) as error:
                    raise ImportInboxFilesystemError("import_package_manifest_invalid") from error
                finally:
                    if not keep_descriptor:
                        os.close(child_descriptor)
            current_root_identity = _require_directory_identity(
                os.fstat(root_descriptor),
                field_name="inbox root",
            )
            if current_root_identity != root_identity:
                raise ImportInboxFilesystemError("import_inbox_root_identity_changed")
            if len(matches) != 1:
                for descriptor, _package in matches:
                    os.close(descriptor)
                    matched_descriptors.discard(descriptor)
                code = "import_package_not_found" if not matches else "import_package_ambiguous"
                raise ImportInboxFilesystemError(code)
            selected_descriptor, package = matches[0]
            matched_descriptors.discard(selected_descriptor)
            handle = _PosixImportPackageHandle(
                package_descriptor=selected_descriptor,
                package=package,
            )
            selected_descriptor = None
            try:
                final_root_identity = _require_directory_identity(
                    os.fstat(root_descriptor),
                    field_name="inbox root",
                )
                if final_root_identity != root_identity:
                    raise ImportInboxFilesystemError("import_inbox_root_identity_changed")
                yield handle
            finally:
                handle.close()
        finally:
            for descriptor in matched_descriptors:
                os.close(descriptor)
            if selected_descriptor is not None:
                os.close(selected_descriptor)
            os.close(root_descriptor)


class _PosixImportPackageHandle(ImportPackageHandlePort):
    """持有包目录句柄，并把完整树身份固定到一次处理。"""

    def __init__(
        self,
        *,
        package_descriptor: int,
        package: ImmutableImportPackageV1,
    ) -> None:
        self._descriptor = package_descriptor
        self._package = package
        self._closed = False
        self._tree_identity = _inventory_package_tree(
            package_descriptor,
            expected_object_paths={item.relative_path for item in package.objects},
        )
        if _read_stable_manifest(package_descriptor) != package.manifest_canonical_bytes:
            raise ImportInboxFilesystemError("import_package_manifest_changed_during_open")
        confirmed_tree_identity = _inventory_package_tree(
            package_descriptor,
            expected_object_paths={item.relative_path for item in package.objects},
        )
        if confirmed_tree_identity != self._tree_identity:
            raise ImportInboxFilesystemError("import_package_tree_changed_during_open")

    @property
    def package(self) -> ImmutableImportPackageV1:
        """返回打开目录时已验证的不可变清单。"""

        return self._package

    @contextmanager
    def open_object(self, item: ImportObjectV1) -> Iterator[StableObjectReaderPort]:
        """用逐级 openat/O_NOFOLLOW 打开清单对象并先完成流式字节核对。"""

        self._require_open()
        if not isinstance(item, ImportObjectV1) or item not in self._package.objects:
            raise ImportInboxFilesystemError("import_object_not_in_bound_manifest")
        descriptor = _open_relative_regular_file(self._descriptor, item.relative_path)
        reader: _StableObjectReader | None = None
        try:
            reader = _StableObjectReader(
                descriptor=descriptor,
                expected_size=item.size_bytes,
                expected_digest=item.sha256,
            )
            descriptor = -1
            yield reader
            reader.verify_unchanged()
        finally:
            if reader is not None:
                reader.close()
            elif descriptor >= 0:
                os.close(descriptor)

    def verify_tree_unchanged(self) -> None:
        """重新遍历包树并逐项比较内核身份和精确路径集合。"""

        self._require_open()
        current = _inventory_package_tree(
            self._descriptor,
            expected_object_paths={item.relative_path for item in self._package.objects},
        )
        if current != self._tree_identity:
            raise ImportInboxFilesystemError("import_package_tree_identity_changed")
        manifest = _read_stable_manifest(self._descriptor)
        reparsed = ImmutableImportPackageV1.from_canonical_bytes(manifest)
        if reparsed.manifest_canonical_bytes != self._package.manifest_canonical_bytes:
            raise ImportInboxFilesystemError("import_package_manifest_changed")

    def close(self) -> None:
        """关闭唯一包目录句柄；关闭后不得再次读取。"""

        if not self._closed:
            self._closed = True
            os.close(self._descriptor)

    def _require_open(self) -> None:
        """拒绝在句柄生命周期结束后继续处理。"""

        if self._closed:
            raise ImportInboxFilesystemError("import_package_handle_closed")


def _delete_verified_workbench_copy(root: Path, handle: _PosixImportPackageHandle) -> None:
    """只删除原目录句柄绑定的单文件工作台副本，不递归追随任何路径。"""

    _require_maintenance_dir_fd_support()
    item = handle.package.objects[0]
    expected = handle._tree_identity
    if set(expected) != {"", _MANIFEST_NAME, item.relative_path}:
        raise ImportInboxFilesystemError("import_maintenance_package_tree_invalid")
    if (expected[""].owner_uid != 0 or stat.S_IMODE(expected[""].mode) != 0o750
            or any(expected[name].owner_uid != 0 or stat.S_IMODE(expected[name].mode) != 0o440
                   for name in (_MANIFEST_NAME, item.relative_path))):
        raise ImportInboxFilesystemError("import_maintenance_package_owner_invalid")
    root_descriptor = _open_absolute_directory(root)
    try:
        root_identity = _require_directory_identity(os.fstat(root_descriptor), field_name="inbox root")
        if root_identity.owner_uid != 0:
            raise ImportInboxFilesystemError("import_maintenance_root_owner_invalid")
        _require_not_group_or_world_writable(root_identity, field_name="inbox root")
        package_identity = _FileIdentityV1.from_stat(os.stat(
            handle.package.package_ref, dir_fd=root_descriptor, follow_symlinks=False,
        ))
        if package_identity != expected[""]:
            raise ImportInboxFilesystemError("import_maintenance_package_identity_changed")
        for name in (item.relative_path, _MANIFEST_NAME):
            if _FileIdentityV1.from_stat(os.stat(
                name, dir_fd=handle._descriptor, follow_symlinks=False,
            )) != expected[name]:
                raise ImportInboxFilesystemError("import_maintenance_file_identity_changed")
        os.unlink(item.relative_path, dir_fd=handle._descriptor)
        _remove_bound_manifest_and_directory(
            root_descriptor=root_descriptor, package_descriptor=handle._descriptor,
            package_ref=handle.package.package_ref, package_identity=expected[""],
            manifest_identity=expected[_MANIFEST_NAME],
        )
    finally:
        os.close(root_descriptor)


def _remove_bound_manifest_and_directory(
    *, root_descriptor: int, package_descriptor: int, package_ref: str,
    package_identity: _FileIdentityV1, manifest_identity: _FileIdentityV1,
) -> None:
    """在已核准的原目录句柄下删除清单，再核原 inode 并持久化目录移除。"""

    original = (
        package_identity.device, package_identity.inode, package_identity.mode,
        package_identity.owner_uid, package_identity.owner_gid, package_identity.link_count,
    )

    def stable_directory_identity() -> bool:
        current = _require_directory_identity(os.stat(
            package_ref, dir_fd=root_descriptor, follow_symlinks=False,
        ), field_name="inbox package")
        opened = _require_directory_identity(os.fstat(package_descriptor), field_name="inbox package")
        return current == opened and (
            current.device, current.inode, current.mode,
            current.owner_uid, current.owner_gid, current.link_count,
        ) == original

    if (not stable_directory_identity()
            or _FileIdentityV1.from_stat(os.stat(
                _MANIFEST_NAME, dir_fd=package_descriptor, follow_symlinks=False,
            )) != manifest_identity):
        raise ImportInboxFilesystemError("import_maintenance_package_identity_changed")
    os.unlink(_MANIFEST_NAME, dir_fd=package_descriptor)
    os.fsync(package_descriptor)
    if _list_directory_names(package_descriptor, field_name="inbox package"):
        raise ImportInboxFilesystemError("import_maintenance_package_not_empty")
    if not stable_directory_identity():
        raise ImportInboxFilesystemError("import_maintenance_package_identity_changed")
    os.rmdir(package_ref, dir_fd=root_descriptor)
    os.fsync(root_descriptor)


def _require_maintenance_dir_fd_support() -> None:
    """不允许删除路径降级为非稳定的宿主字符串拼接。"""

    if os.unlink not in os.supports_dir_fd or os.rmdir not in os.supports_dir_fd:
        raise ImportInboxFilesystemError("import_maintenance_dir_fd_unavailable")


class _StableObjectReader(StableObjectReaderPort):
    """用 pread 流式读取且不改变 SCM_RIGHTS 共享偏移的稳定文件。"""

    def __init__(self, *, descriptor: int, expected_size: int, expected_digest: str) -> None:
        self._descriptor = descriptor
        self._closed = False
        self._identity = _require_regular_file_identity(
            os.fstat(descriptor),
            field_name="import object",
            require_single_link=True,
        )
        _require_not_group_or_world_writable(self._identity, field_name="import object")
        _require_not_sparse(self._identity, field_name="import object")
        if self._identity.size_bytes != expected_size:
            raise ImportInboxFilesystemError("import_object_size_mismatch")
        digest, byte_count = _digest_descriptor(descriptor, size_bytes=expected_size)
        if byte_count != expected_size or digest != expected_digest:
            raise ImportInboxFilesystemError("import_object_digest_mismatch")
        self.verify_unchanged()

    @property
    def descriptor(self) -> int:
        """返回仍在当前上下文内的只读稳定文件描述符。"""

        self._require_open()
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        """返回打开时固定的精确大小。"""

        return self._identity.size_bytes

    def iter_chunks(self, *, chunk_size: int = _READ_CHUNK_BYTES) -> Iterator[bytes]:
        """以 pread 顺序读取，短读、增长或截断均失败。"""

        self._require_open()
        if type(chunk_size) is not int or not 1 <= chunk_size <= 8_388_608:
            raise ImportInboxFilesystemError("import_object_chunk_size_invalid")
        offset = 0
        while offset < self._identity.size_bytes:
            requested = min(chunk_size, self._identity.size_bytes - offset)
            chunk = os.pread(self._descriptor, requested, offset)
            if len(chunk) != requested:
                raise ImportInboxFilesystemError("import_object_short_read")
            offset += len(chunk)
            yield chunk
        if os.pread(self._descriptor, 1, self._identity.size_bytes):
            raise ImportInboxFilesystemError("import_object_grew_during_read")

    def verify_unchanged(self) -> None:
        """要求当前 fstat 与打开并完成摘要时的全部身份字段相同。"""

        self._require_open()
        current = _require_regular_file_identity(
            os.fstat(self._descriptor),
            field_name="import object",
            require_single_link=True,
        )
        if current != self._identity:
            raise ImportInboxFilesystemError("import_object_identity_changed")

    def close(self) -> None:
        """关闭稳定句柄。"""

        if not self._closed:
            self._closed = True
            os.close(self._descriptor)

    def _require_open(self) -> None:
        """拒绝使用已经关闭的文件描述符。"""

        if self._closed:
            raise ImportInboxFilesystemError("import_object_handle_closed")


def _open_absolute_directory(path: Path) -> int:
    """以 O_NOFOLLOW 打开固定绝对目录。"""

    try:
        return os.open(path, _OPEN_DIRECTORY_FLAGS | _OPEN_NOFOLLOW | _OPEN_CLOEXEC)
    except OSError as error:
        raise ImportInboxFilesystemError("import_inbox_root_unavailable") from error


def _open_child_directory(parent_descriptor: int, name: str) -> int:
    """在可信父句柄下打开一个普通目录并比较 lstat/fstat 身份。"""

    descriptor = -1
    try:
        before = _FileIdentityV1.from_stat(os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False))
        descriptor = os.open(
            name,
            _OPEN_DIRECTORY_FLAGS | _OPEN_NOFOLLOW | _OPEN_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        after = _FileIdentityV1.from_stat(os.fstat(descriptor))
    except OSError as error:
        if descriptor >= 0:
            os.close(descriptor)
        raise ImportInboxFilesystemError("import_directory_open_failed") from error
    if before != after or not stat.S_ISDIR(after.mode):
        os.close(descriptor)
        raise ImportInboxFilesystemError("import_directory_identity_mismatch")
    return descriptor


def _open_relative_regular_file(package_descriptor: int, relative_path: str) -> int:
    """逐段相对打开对象，绝不把清单路径拼成宿主绝对路径。"""

    segments = relative_path.split("/")
    current = os.dup(package_descriptor)
    descriptor = -1
    try:
        for segment in segments[:-1]:
            next_descriptor = _open_child_directory(current, segment)
            os.close(current)
            current = next_descriptor
            directory_identity = _require_directory_identity(
                os.fstat(current),
                field_name="import object parent",
            )
            _require_not_group_or_world_writable(directory_identity, field_name="import object parent")
        name = segments[-1]
        before = _FileIdentityV1.from_stat(os.stat(name, dir_fd=current, follow_symlinks=False))
        descriptor = os.open(
            name,
            os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_NONBLOCK,
            dir_fd=current,
        )
        after = _FileIdentityV1.from_stat(os.fstat(descriptor))
        if before != after:
            raise ImportInboxFilesystemError("import_object_open_identity_mismatch")
        _require_regular_file_identity(os.fstat(descriptor), field_name="import object", require_single_link=True)
        result = descriptor
        descriptor = -1
        return result
    except OSError as error:
        raise ImportInboxFilesystemError("import_object_open_failed") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(current)


def _read_stable_manifest(package_descriptor: int) -> bytes:
    """从固定文件名稳定读取完整清单，并在解码前核对单链接普通文件身份。"""

    descriptor = -1
    try:
        before = _FileIdentityV1.from_stat(os.stat(_MANIFEST_NAME, dir_fd=package_descriptor, follow_symlinks=False))
        descriptor = os.open(
            _MANIFEST_NAME,
            os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_NONBLOCK,
            dir_fd=package_descriptor,
        )
        identity = _require_regular_file_identity(
            os.fstat(descriptor),
            field_name="manifest.json",
            require_single_link=True,
        )
        if before != identity:
            raise ImportInboxFilesystemError("import_manifest_open_identity_mismatch")
        if identity.size_bytes > _MANIFEST_MAXIMUM_BYTES:
            raise ImportInboxFilesystemError("import_manifest_size_limit_exceeded")
        _require_not_group_or_world_writable(identity, field_name="manifest.json")
        _require_not_sparse(identity, field_name="manifest.json")
        chunks = bytearray()
        offset = 0
        while offset < identity.size_bytes:
            requested = min(_READ_CHUNK_BYTES, identity.size_bytes - offset)
            chunk = os.pread(descriptor, requested, offset)
            if len(chunk) != requested:
                raise ImportInboxFilesystemError("import_manifest_short_read")
            chunks.extend(chunk)
            offset += len(chunk)
        if os.pread(descriptor, 1, identity.size_bytes):
            raise ImportInboxFilesystemError("import_manifest_grew_during_read")
        if _FileIdentityV1.from_stat(os.fstat(descriptor)) != identity:
            raise ImportInboxFilesystemError("import_manifest_identity_changed")
        return bytes(chunks)
    except OSError as error:
        raise ImportInboxFilesystemError("import_manifest_read_failed") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _inventory_package_tree(
    package_descriptor: int,
    *,
    expected_object_paths: set[str],
) -> Mapping[str, _FileIdentityV1]:
    """递归固定目录和文件身份，并拒绝未登记文件、空目录或特殊对象。"""

    expected_files = {_MANIFEST_NAME, *expected_object_paths}
    expected_directories: set[str] = set()
    for path in expected_object_paths:
        segments = path.split("/")
        expected_directories.update("/".join(segments[:index]) for index in range(1, len(segments)))
    identities: dict[str, _FileIdentityV1] = {
        "": _require_directory_identity(os.fstat(package_descriptor), field_name="import package root")
    }
    _require_not_group_or_world_writable(identities[""], field_name="import package root")

    def visit(directory_descriptor: int, prefix: str) -> None:
        for name in _list_directory_names(directory_descriptor, field_name=f"import package {prefix or '/'}"):
            relative_path = name if not prefix else f"{prefix}/{name}"
            before = _FileIdentityV1.from_stat(os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False))
            if stat.S_ISDIR(before.mode):
                if relative_path not in expected_directories:
                    raise ImportInboxFilesystemError("import_package_unregistered_directory")
                child = _open_child_directory(directory_descriptor, name)
                try:
                    identity = _require_directory_identity(
                        os.fstat(child),
                        field_name=f"import directory {relative_path}",
                    )
                    _require_not_group_or_world_writable(
                        identity,
                        field_name=f"import directory {relative_path}",
                    )
                    identities[f"{relative_path}/"] = identity
                    visit(child, relative_path)
                finally:
                    os.close(child)
                continue
            identity = _require_regular_file_identity(
                before,
                field_name=f"import file {relative_path}",
                require_single_link=True,
            )
            _require_not_group_or_world_writable(identity, field_name=f"import file {relative_path}")
            _require_not_sparse(identity, field_name=f"import file {relative_path}")
            if relative_path not in expected_files:
                raise ImportInboxFilesystemError("import_package_unregistered_file")
            identities[relative_path] = identity

    visit(package_descriptor, "")
    if {path for path in identities if path and not path.endswith("/")} != expected_files:
        raise ImportInboxFilesystemError("import_package_file_set_mismatch")
    if {path[:-1] for path in identities if path.endswith("/")} != expected_directories:
        raise ImportInboxFilesystemError("import_package_directory_set_mismatch")
    return identities


def _list_directory_names(descriptor: int, *, field_name: str) -> list[str]:
    """返回按 UTF-8 字节排序且无控制字符的目录项。"""

    try:
        names = os.listdir(descriptor)
    except OSError as error:
        raise ImportInboxFilesystemError("import_directory_list_failed") from error
    encoded_names: list[tuple[bytes, str]] = []
    for name in names:
        if (
            not isinstance(name, str)
            or not name
            or "/" in name
            or any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in name)
        ):
            raise ImportInboxFilesystemError(f"{field_name}: import_directory_name_invalid")
        try:
            encoded = name.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ImportInboxFilesystemError(f"{field_name}: import_directory_name_invalid") from None
        encoded_names.append((encoded, name))
    return [name for _encoded, name in sorted(encoded_names)]


def _digest_descriptor(descriptor: int, *, size_bytes: int) -> tuple[str, int]:
    """用稳定偏移流式求 SHA-256，不把文件内容汇总到内存。"""

    digest = sha256()
    offset = 0
    while offset < size_bytes:
        requested = min(_READ_CHUNK_BYTES, size_bytes - offset)
        chunk = os.pread(descriptor, requested, offset)
        if len(chunk) != requested:
            raise ImportInboxFilesystemError("import_object_short_read")
        digest.update(chunk)
        offset += len(chunk)
    if os.pread(descriptor, 1, size_bytes):
        raise ImportInboxFilesystemError("import_object_grew_during_hash")
    return f"sha256:{digest.hexdigest()}", offset


def _require_directory_identity(value: os.stat_result, *, field_name: str) -> _FileIdentityV1:
    """返回普通目录身份。"""

    identity = _FileIdentityV1.from_stat(value)
    if not stat.S_ISDIR(identity.mode):
        raise ImportInboxFilesystemError(f"{field_name}: import_expected_directory")
    return identity


def _require_regular_file_identity(
    value: os.stat_result | _FileIdentityV1,
    *,
    field_name: str,
    require_single_link: bool,
) -> _FileIdentityV1:
    """返回普通文件身份并按需要拒绝硬链接。"""

    identity = value if isinstance(value, _FileIdentityV1) else _FileIdentityV1.from_stat(value)
    if not stat.S_ISREG(identity.mode):
        raise ImportInboxFilesystemError(f"{field_name}: import_expected_regular_file")
    if require_single_link and identity.link_count != 1:
        raise ImportInboxFilesystemError(f"{field_name}: import_hardlink_forbidden")
    return identity


def _require_not_group_or_world_writable(identity: _FileIdentityV1, *, field_name: str) -> None:
    """拒绝组用户或其他用户可改写的来源对象。"""

    if stat.S_IMODE(identity.mode) & 0o022:
        raise ImportInboxFilesystemError(f"{field_name}: import_unauthorized_write_bits")


def _require_not_sparse(identity: _FileIdentityV1, *, field_name: str) -> None:
    """在提供 st_blocks 的 POSIX 文件系统拒绝稀疏替代对象。"""

    if identity.size_bytes > 0:
        allocated_bytes = identity.allocated_blocks * 512
        if allocated_bytes < identity.size_bytes:
            raise ImportInboxFilesystemError(f"{field_name}: import_sparse_file_forbidden")


def _require_posix_openat_support() -> None:
    """Windows 或缺少 O_NOFOLLOW/pread/dir_fd 时明确失败，不使用路径降级。"""

    if (
        os.name != "posix"
        or _OPEN_NOFOLLOW == 0
        or _OPEN_NONBLOCK == 0
        or not hasattr(os, "pread")
        or os.open not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or os.stat not in os.supports_follow_symlinks
        or os.listdir not in os.supports_fd
    ):
        raise ImportInboxFilesystemError("import_posix_stable_handle_unavailable")


def _require_uuidv7(value: str, *, field_name: str) -> None:
    """验证规范 UUIDv7 目录和空间身份。"""

    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise ImportInboxFilesystemError(f"{field_name}: import_uuidv7_invalid") from None
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise ImportInboxFilesystemError(f"{field_name}: import_uuidv7_invalid")


def _require_digest(value: str, *, field_name: str) -> None:
    """验证带算法前缀的小写 SHA-256 文本。"""

    if not is_sha256_v1(value):
        raise ImportInboxFilesystemError(f"{field_name}: import_digest_invalid")
