"""在空间专属 POSIX 根内流式写入并原子发布不可变内容对象。"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Final

from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
    link_unnamed_inode_at_v1,
)
from knowledge_base.adapters.execution.storage_capacity import observe_directory_capacity_v1
from knowledge_base.domain.execution.storage_capacity import (
    StorageCapacityProfileV1,
    StorageCapacitySnapshotV1,
    StorageCapacityUnavailable,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.content import ContentAddressedObjectLocationV1
from knowledge_base.ports.content import ContentAddressedPathPolicyPort
from knowledge_base.ports.imports import (
    ContentAddressedWriteResultV1,
    StableObjectReaderPort,
)

__all__ = [
    "ContentAddressedStoreError",
    "ContentAddressedStoreUnavailable",
    "PosixContentAddressedReadHandleV1",
    "PosixContentAddressedStore",
    "Sha256TwoLevelContentAddressedPathPolicyV1",
]

_IO_CHUNK_BYTES: Final[int] = 1_048_576
_DIRECTORY_MODE: Final[int] = 0o700
_STORED_FILE_MODE: Final[int] = 0o400
_PATH_POLICY_ID: Final[str] = "sha256_two_level_full_digest_v1"
_CAS_PROJECT_RESERVE_BYTES: Final[int] = 1_073_741_824
_OPEN_DIRECTORY_FLAGS: Final[int] = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
_OPEN_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_OPEN_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_OPEN_NONBLOCK: Final[int] = int(getattr(os, "O_NONBLOCK", 0))
_OPEN_TMPFILE: Final[int] = int(getattr(os, "O_TMPFILE", 0))


class ContentAddressedStoreError(RuntimeError):
    """文件身份、内容核对、同步或禁止覆盖发布失败。"""


class ContentAddressedStoreUnavailable(ContentAddressedStoreError):
    """当前平台或未注入登记路径策略使安全写入不可用。"""


class Sha256TwoLevelContentAddressedPathPolicyV1:
    """把 SHA-256 映射为 ``sha256/aa/bb/<完整十六进制摘要>``。

    ``PosixContentAddressedStore`` 的 ``root`` 必须已经指向当前知识库空间独占的
    CAS 根。本策略只形成该根下的确定相对位置，不接受空间、来源路径或调用方
    提供的文件名，因此相同空间内同摘要只有一个可能位置。
    """

    policy_id: Final[str] = _PATH_POLICY_ID

    def resolve(
        self,
        *,
        digest: str,
        size_bytes: int,
    ) -> ContentAddressedObjectLocationV1:
        """验证来源身份后返回固定三层目录和完整摘要文件名。

        参数:
            digest（str）表示带 ``sha256:`` 前缀的完整小写内容摘要。
            size_bytes（int）表示待定位对象必须具有的正整数字节长度。

        返回:
            ContentAddressedObjectLocationV1: 只含固定相对目录与完整摘要文件名的对象位置。
        """

        try:
            _require_digest(digest)
        except ContentAddressedStoreError as error:
            raise ContentAddressedStoreUnavailable("cas_path_digest_invalid") from error
        if type(size_bytes) is not int or size_bytes < 1:
            raise ContentAddressedStoreUnavailable("cas_path_size_invalid")
        digest_hex = digest[7:]
        return ContentAddressedObjectLocationV1(
            content_ref=digest,
            directory_names=("sha256", digest_hex[:2], digest_hex[2:4]),
            object_name=digest_hex,
        )


@dataclass(frozen=True, slots=True)
class _DirectoryIdentityV1:
    """足以证明打开目录与父目录名字仍指向同一对象的元数据。"""

    device: int
    inode: int
    mode: int
    owner_uid: int
    owner_gid: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> _DirectoryIdentityV1:
        """复制目录绑定复核需要的稳定字段。"""

        return cls(
            device=value.st_dev,
            inode=value.st_ino,
            mode=value.st_mode,
            owner_uid=value.st_uid,
            owner_gid=value.st_gid,
        )


@dataclass(frozen=True, slots=True)
class _DirectoryBindingV1:
    """一层已打开目录及其父句柄中的名字绑定。"""

    parent_descriptor: int | None
    name: str
    descriptor: int
    identity: _DirectoryIdentityV1


@dataclass(frozen=True, slots=True)
class _FileIdentityV1:
    """检测替换、硬链接、稀疏化和读中改写所需的文件字段。"""

    device: int
    inode: int
    mode: int
    owner_uid: int
    owner_gid: int
    link_count: int
    size_bytes: int
    modified_ns: int
    changed_ns: int
    allocated_blocks: int | None

    @classmethod
    def from_stat(cls, value: os.stat_result) -> _FileIdentityV1:
        """复制普通文件前后比较需要的内核字段。"""

        raw_blocks = getattr(value, "st_blocks", None)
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
            allocated_blocks=int(raw_blocks) if raw_blocks is not None else None,
        )


class PosixContentAddressedReadHandleV1:
    """保持最终对象、父目录名字和打开时内核身份一致的只读句柄。"""

    def __init__(
        self,
        *,
        descriptor: int,
        parent_descriptor: int,
        object_name: str,
        content_ref: str,
        identity: _FileIdentityV1,
    ) -> None:
        """只接收已经由 ``PosixContentAddressedStore`` 验证的内部值。

        参数:
            descriptor（int）表示保持打开且只读的最终对象文件描述符。
            parent_descriptor（int）表示保持打开的对象直接父目录描述符。
            object_name（str）表示父目录内必须持续指向同一 inode 的完整摘要文件名。
            content_ref（str）表示冻结路径策略为该对象生成的内容引用。
            identity（_FileIdentityV1）表示打开时复制且供后续不变性核验的内核文件身份。
        """

        self._descriptor = descriptor
        self._parent_descriptor = parent_descriptor
        self._object_name = object_name
        self._content_ref = content_ref
        self._identity = identity

    @property
    def descriptor(self) -> int:
        """返回上下文存续期间保持打开的只读文件描述符。

        返回:
            int: 已通过最终对象身份检查且由本句柄持有的文件描述符。
        """

        return self._descriptor

    @property
    def size_bytes(self) -> int:
        """返回打开时已经核对的精确对象字节数。

        返回:
            int: 打开时内核身份中记录且保持不变的对象长度。
        """

        return self._identity.size_bytes

    @property
    def content_ref(self) -> str:
        """返回由冻结路径策略解析并实际打开的内容引用。

        返回:
            str: 与最终文件名和调用方预期摘要一致的带前缀内容引用。
        """

        return self._content_ref

    def iter_chunks(self, *, chunk_size: int = _IO_CHUNK_BYTES) -> Iterator[bytes]:
        """从偏移零流式读取完整对象，不改变共享文件偏移。

        参数:
            chunk_size（int）表示每次 ``pread`` 允许返回的最大字节数。

        产出:
            bytes: 从对象首字节到末字节连续产生的非空字节块。
        """

        yield from self.iter_range_chunks(
            start_byte=0,
            end_byte_exclusive=self._identity.size_bytes,
            chunk_size=chunk_size,
        )

    def iter_range_chunks(
        self,
        *,
        start_byte: int,
        end_byte_exclusive: int,
        chunk_size: int = 65_536,
    ) -> Iterator[bytes]:
        """从稳定描述符读取一个有界半开区间。

        参数:
            start_byte（int）表示相对对象起点的包含式首字节偏移。
            end_byte_exclusive（int）表示不得超过对象长度的排除式末字节偏移。
            chunk_size（int）表示单次 ``pread`` 允许返回的最大字节数。

        产出:
            bytes: 按偏移顺序完整覆盖指定半开区间的非空字节块。
        """

        if (
            type(start_byte) is not int
            or type(end_byte_exclusive) is not int
            or type(chunk_size) is not int
            or start_byte < 0
            or end_byte_exclusive <= start_byte
            or end_byte_exclusive > self._identity.size_bytes
            or not 1 <= chunk_size <= _IO_CHUNK_BYTES
        ):
            raise ContentAddressedStoreError("cas_read_range_invalid")
        self.verify_unchanged()
        offset = start_byte
        try:
            while offset < end_byte_exclusive:
                requested = min(chunk_size, end_byte_exclusive - offset)
                chunk = os.pread(self._descriptor, requested, offset)
                if not chunk or len(chunk) > requested:
                    raise ContentAddressedStoreError("cas_object_short_read")
                offset += len(chunk)
                yield chunk
        except ContentAddressedStoreError:
            raise
        except OSError as error:
            raise ContentAddressedStoreError("cas_object_read_failed") from error
        if offset != end_byte_exclusive:
            raise ContentAddressedStoreError("cas_object_short_read")
        self.verify_unchanged()

    def verify_unchanged(self) -> None:
        """重新核对描述符、父目录名字、权限和完整文件身份。"""

        try:
            opened = os.fstat(self._descriptor)
            named = os.stat(
                self._object_name,
                dir_fd=self._parent_descriptor,
                follow_symlinks=False,
            )
            current = _FileIdentityV1.from_stat(opened)
            _require_stored_file(
                current,
                expected_size_bytes=self._identity.size_bytes,
                code="cas_open_object_identity_changed",
                expected_owner_uid=self._identity.owner_uid,
            )
        except ContentAddressedStoreError:
            raise
        except OSError as error:
            raise ContentAddressedStoreError("cas_open_object_verify_failed") from error
        if current != self._identity or not os.path.samestat(opened, named):
            raise ContentAddressedStoreError("cas_open_object_identity_changed")


class PosixContentAddressedStore:
    """以稳定 dirfd、匿名 inode 和不可覆盖链接发布 CAS，完整回读后同步目录。

    适配器不决定摘要到路径的映射。调用方必须注入冻结路径策略，并把 `root`
    绑定到当前空间独占挂载；目录创建、匿名写入和最终名称均锚定该句柄树。
    发布前中断由内核释放匿名字节；已发布对象的回收由 PostgreSQL 生命周期裁决。
    """

    def __init__(
        self,
        *,
        root: Path,
        path_policy: ContentAddressedPathPolicyPort,
        capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
    ) -> None:
        """保存词法规范绝对根和显式路径策略，不在构造时触碰文件系统。

        参数:
            root（Path）表示当前知识空间独占且词法规范的 POSIX 绝对 CAS 根。
            path_policy（ContentAddressedPathPolicyPort）表示把摘要唯一映射到根内相对位置的冻结策略。
            capacity_profile（StorageCapacityProfileV1）表示密封父任务提供的安装策略。
        """

        root_parts = PurePosixPath(root.as_posix()).parts if isinstance(root, Path) else ()
        if (
            not isinstance(root, Path)
            or not is_host_absolute_path_v1(root)
            or len(root_parts) < 2
            or any(component in {"", ".", ".."} for component in root_parts[1:])
        ):
            raise ContentAddressedStoreUnavailable("cas_root_path_invalid")
        _require_frozen_path_policy_identity(path_policy)
        self._root = root
        self._path_policy = path_policy
        self._capacity_profile = capacity_profile

    def write(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> ContentAddressedWriteResultV1:
        """写入一个来源；碰撞时只接受与来源逐字节相同的稳定既有对象。

        参数:
            reader（StableObjectReaderPort）表示可重复分段读取且能够复核身份未变化的来源对象。
            expected_digest（str）表示对完整来源预先计算的带前缀 SHA-256。
            expected_size_bytes（int）表示来源和最终对象都必须满足的精确字节长度。

        返回:
            ContentAddressedWriteResultV1: 已新建或逐字节核验既有对象后的稳定引用、摘要和长度。
        """

        _require_posix_runtime()
        _require_digest(expected_digest)
        if type(expected_size_bytes) is not int or expected_size_bytes < 1:
            raise ContentAddressedStoreError("cas_expected_size_invalid")
        location = self._resolve_location(
            digest=expected_digest,
            size_bytes=expected_size_bytes,
        )
        source_identity = _require_source_identity(
            reader,
            expected_size_bytes=expected_size_bytes,
        )
        reader.verify_unchanged()

        with _open_absolute_directory_chain(self._root) as root_bindings:
            root_descriptor = root_bindings[-1].descriptor
            _require_private_directory(root_bindings[-1].identity, code="cas_root_permissions_invalid")
            with _open_or_create_relative_parent(
                root_descriptor,
                location.directory_names,
                capacity_profile=self._capacity_profile,
            ) as parent_bindings:
                parent_descriptor = parent_bindings[-1].descriptor if parent_bindings else root_descriptor
                existing = _stat_optional(parent_descriptor, location.object_name)
                if existing is not None:
                    _compare_named_object_to_source(
                        parent_descriptor=parent_descriptor,
                        object_name=location.object_name,
                        reader=reader,
                        source_identity=source_identity,
                        expected_digest=expected_digest,
                        expected_size_bytes=expected_size_bytes,
                    )
                else:
                    try:
                        _require_ordinary_write_capacity_v1(parent_descriptor, self._capacity_profile)
                        _require_new_object_capacity(
                            parent_descriptor,
                            expected_size_bytes=expected_size_bytes,
                        )
                    except ContentAddressedStoreUnavailable:
                        # 预检与另一个同摘要写者并发时，已经发布的对象不再需要本轮预留。
                        if _stat_optional(parent_descriptor, location.object_name) is None:
                            raise
                        _compare_named_object_to_source(
                            parent_descriptor=parent_descriptor,
                            object_name=location.object_name,
                            reader=reader,
                            source_identity=source_identity,
                            expected_digest=expected_digest,
                            expected_size_bytes=expected_size_bytes,
                        )
                    else:
                        self._create_and_publish(
                            parent_descriptor=parent_descriptor,
                            object_name=location.object_name,
                            reader=reader,
                            source_identity=source_identity,
                            expected_digest=expected_digest,
                            expected_size_bytes=expected_size_bytes,
                        )
                # 去重也可能观察到另一个写者尚未同步的新名称；成功返回前统一使名称耐久。
                os.fsync(parent_descriptor)
                _verify_source_unchanged(reader, source_identity)
                if (
                    self._resolve_location(
                        digest=expected_digest,
                        size_bytes=expected_size_bytes,
                    )
                    != location
                ):
                    raise ContentAddressedStoreError("cas_path_policy_changed_during_write")

        return ContentAddressedWriteResultV1(
            content_ref=location.content_ref,
            digest=expected_digest,
            size_bytes=expected_size_bytes,
        )

    def observe_capacity(self) -> StorageCapacitySnapshotV1:
        """保持已挂载 CAS 根和全部祖先 FD 打开后观测；身份或读取失败按紧急档返回。

        返回:
            StorageCapacitySnapshotV1: 当前持久数据挂载的可用容量，不把容器父目录的镜像层当作 data。
        """

        try:
            _require_posix_runtime()
            with _open_absolute_directory_chain(self._root) as bindings:
                snapshot = observe_directory_capacity_v1(bindings[-1].descriptor, profile=self._capacity_profile)
            return snapshot
        except (ContentAddressedStoreError, OSError):
            return StorageCapacitySnapshotV1(None, None, self._capacity_profile)

    @contextmanager
    def open(
        self,
        *,
        expected_digest: str,
        expected_size_bytes: int,
        expected_owner_uid: int | None = None,
    ) -> Iterator[PosixContentAddressedReadHandleV1]:
        """只按摘要定位并打开既有对象，退出前再次证明名字和句柄未变化。

        参数:
            expected_digest（str）表示用于唯一定位且必须与正文匹配的带前缀 SHA-256。
            expected_size_bytes（int）表示目录调用方登记的精确对象长度。
            expected_owner_uid（int | None）表示可信安装确定的只读对象所有者；省略时要求当前进程所有。
                此参数不改变写入身份、文件权限或内核读取权限。

        产出:
            PosixContentAddressedReadHandleV1: 仅产生一个保持对象和父目录打开的稳定只读句柄。
        """

        _require_posix_runtime()
        _require_digest(expected_digest)
        if expected_owner_uid is not None and (type(expected_owner_uid) is not int or expected_owner_uid < 0):
            raise ContentAddressedStoreError("cas_read_owner_invalid")
        if type(expected_size_bytes) is not int or expected_size_bytes < 1:
            raise ContentAddressedStoreError("cas_expected_size_invalid")
        location = self._resolve_location(
            digest=expected_digest,
            size_bytes=expected_size_bytes,
        )
        with _open_absolute_directory_chain(self._root) as root_bindings:
            root_descriptor = root_bindings[-1].descriptor
            _require_private_directory(
                root_bindings[-1].identity,
                code="cas_root_permissions_invalid",
                expected_owner_uid=expected_owner_uid,
            )
            with _open_existing_relative_parent(
                root_descriptor,
                location.directory_names,
                expected_owner_uid=expected_owner_uid,
            ) as parent_bindings:
                parent_descriptor = parent_bindings[-1].descriptor if parent_bindings else root_descriptor
                descriptor = -1
                try:
                    named = os.stat(
                        location.object_name,
                        dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                    descriptor = os.open(
                        location.object_name,
                        os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_NONBLOCK,
                        dir_fd=parent_descriptor,
                    )
                    opened = os.fstat(descriptor)
                    if not os.path.samestat(named, opened):
                        raise ContentAddressedStoreError("cas_object_name_identity_mismatch")
                    identity = _FileIdentityV1.from_stat(opened)
                    _require_stored_file(
                        identity,
                        expected_size_bytes=expected_size_bytes,
                        code="cas_open_object_identity_invalid",
                        expected_owner_uid=expected_owner_uid,
                    )
                    handle = PosixContentAddressedReadHandleV1(
                        descriptor=descriptor,
                        parent_descriptor=parent_descriptor,
                        object_name=location.object_name,
                        content_ref=location.content_ref,
                        identity=identity,
                    )
                    handle.verify_unchanged()
                    try:
                        yield handle
                    finally:
                        handle.verify_unchanged()
                except ContentAddressedStoreError:
                    raise
                except OSError as error:
                    raise ContentAddressedStoreError("cas_object_open_failed") from error
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)

    def _resolve_location(
        self,
        *,
        digest: str,
        size_bytes: int,
    ) -> ContentAddressedObjectLocationV1:
        """调用显式路径策略，并要求内容引用与来源摘要完全相同。"""

        _require_frozen_path_policy_identity(self._path_policy)
        try:
            location = self._path_policy.resolve(digest=digest, size_bytes=size_bytes)
        except ContentAddressedStoreError:
            raise
        except Exception as error:
            raise ContentAddressedStoreUnavailable("cas_path_policy_failed") from error
        if not isinstance(location, ContentAddressedObjectLocationV1):
            raise ContentAddressedStoreUnavailable("cas_path_policy_result_invalid")
        if location.content_ref != digest:
            raise ContentAddressedStoreUnavailable("cas_content_ref_not_source_digest")
        return location

    @staticmethod
    def _create_and_publish(
        *,
        parent_descriptor: int,
        object_name: str,
        reader: StableObjectReaderPort,
        source_identity: _FileIdentityV1,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> None:
        """同步并核对匿名 inode 后禁止覆盖发布；中断由内核释放未发布字节。"""

        temporary_descriptor = _create_unnamed_temporary(parent_descriptor)
        try:
            _write_source_to_descriptor(
                destination_descriptor=temporary_descriptor,
                reader=reader,
                source_identity=source_identity,
                expected_digest=expected_digest,
                expected_size_bytes=expected_size_bytes,
            )
            os.fchmod(temporary_descriptor, _STORED_FILE_MODE)
            os.fsync(temporary_descriptor)
            temporary_identity = _FileIdentityV1.from_stat(os.fstat(temporary_descriptor))
            _require_unnamed_stored_file(
                temporary_identity,
                expected_size_bytes=expected_size_bytes,
                code="cas_temporary_identity_invalid",
            )
            _compare_descriptor_to_source(
                descriptor=temporary_descriptor,
                expected_identity=temporary_identity,
                reader=reader,
                source_identity=source_identity,
                expected_digest=expected_digest,
                expected_size_bytes=expected_size_bytes,
            )
            try:
                link_unnamed_inode_at_v1(temporary_descriptor, parent_descriptor, object_name)
            except FileExistsError:
                _compare_named_object_to_source(
                    parent_descriptor=parent_descriptor,
                    object_name=object_name,
                    reader=reader,
                    source_identity=source_identity,
                    expected_digest=expected_digest,
                    expected_size_bytes=expected_size_bytes,
                )
                return
            except OSError as error:
                raise ContentAddressedStoreError("cas_atomic_publish_failed") from error
            published_identity = _FileIdentityV1.from_stat(os.fstat(temporary_descriptor))
            _require_stored_file(
                published_identity,
                expected_size_bytes=expected_size_bytes,
                code="cas_published_identity_invalid",
            )
            # 建立唯一名称会合法改变 nlink/ctime；其余身份仍必须是已核对的匿名对象。
            normalized_identity = replace(published_identity, link_count=0, changed_ns=temporary_identity.changed_ns)
            if normalized_identity != temporary_identity:
                raise ContentAddressedStoreError("cas_published_identity_changed")
            _require_named_identity(
                parent_descriptor, object_name, published_identity, code="cas_published_name_changed",
            )
            _compare_named_object_to_source(
                parent_descriptor=parent_descriptor,
                object_name=object_name,
                reader=reader,
                source_identity=source_identity,
                expected_digest=expected_digest,
                expected_size_bytes=expected_size_bytes,
            )
        finally:
            # 发布后的名称可能已被其他发布组采用，失败清理只关闭自身 FD；回收仍由 PG 裁决。
            os.close(temporary_descriptor)


def _require_frozen_path_policy_identity(path_policy: ContentAddressedPathPolicyPort) -> None:
    """要求注入策略逐字声明当前候选锁登记的身份。"""

    try:
        policy_id = path_policy.policy_id
    except ContentAddressedStoreError:
        raise
    except Exception as error:
        raise ContentAddressedStoreUnavailable("cas_path_policy_identity_unavailable") from error
    if policy_id != _PATH_POLICY_ID:
        raise ContentAddressedStoreUnavailable("cas_path_policy_identity_mismatch")


def _require_posix_runtime() -> None:
    """只允许具备稳定 dirfd、pread、匿名文件和不可覆盖链接发布的 Linux。"""

    if (
        os.name != "posix"
        or not sys.platform.startswith("linux")
        or _OPEN_NOFOLLOW == 0
        or _OPEN_CLOEXEC == 0
        or _OPEN_NONBLOCK == 0
        or _OPEN_TMPFILE == 0
        or not hasattr(os, "pread")
        or not hasattr(os, "fstatvfs")
        or not hasattr(os, "geteuid")
        or os.open not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or os.stat not in os.supports_follow_symlinks
        or os.mkdir not in os.supports_dir_fd
        or os.unlink not in os.supports_dir_fd
        or os.link not in os.supports_dir_fd
        or os.link not in os.supports_follow_symlinks
    ):
        raise ContentAddressedStoreUnavailable("cas_posix_stable_handle_unavailable")


def _require_digest(value: object) -> None:
    """要求带算法前缀的小写 SHA-256。"""

    if not is_sha256_v1(value):
        raise ContentAddressedStoreError("cas_expected_digest_invalid")


@contextmanager
def _open_absolute_directory_chain(path: Path) -> Iterator[tuple[_DirectoryBindingV1, ...]]:
    """逐层 O_NOFOLLOW 打开绝对根，并在操作完成后反向核对名字绑定。"""

    components = PurePosixPath(path.as_posix()).parts
    bindings: list[_DirectoryBindingV1] = []
    try:
        root_descriptor = os.open("/", _OPEN_DIRECTORY_FLAGS | _OPEN_NOFOLLOW | _OPEN_CLOEXEC)
        root_identity = _require_directory(os.fstat(root_descriptor), code="cas_root_anchor_invalid")
        bindings.append(_DirectoryBindingV1(None, "/", root_descriptor, root_identity))
        parent_descriptor = root_descriptor
        for component in components[1:]:
            binding = _open_existing_directory(parent_descriptor, component)
            bindings.append(binding)
            parent_descriptor = binding.descriptor
        try:
            yield tuple(bindings)
        finally:
            _verify_directory_bindings(tuple(bindings))
    except ContentAddressedStoreError:
        raise
    except OSError as error:
        raise ContentAddressedStoreError("cas_root_open_or_verify_failed") from error
    finally:
        for binding in reversed(bindings):
            with suppress(OSError):
                os.close(binding.descriptor)


@contextmanager
def _open_or_create_relative_parent(
    root_descriptor: int,
    directory_names: tuple[str, ...],
    *, capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
) -> Iterator[tuple[_DirectoryBindingV1, ...]]:
    """只在根句柄下逐层创建或打开私有目录，并同步每个新目录项。"""

    bindings: list[_DirectoryBindingV1] = []
    parent_descriptor = root_descriptor
    try:
        for name in directory_names:
            try:
                binding = _open_existing_directory(parent_descriptor, name)
            except FileNotFoundError:
                _require_ordinary_write_capacity_v1(parent_descriptor, capacity_profile)
                try:
                    os.mkdir(name, _DIRECTORY_MODE, dir_fd=parent_descriptor)
                except FileExistsError:
                    pass
                else:
                    os.fsync(parent_descriptor)
                binding = _open_existing_directory(parent_descriptor, name)
            bindings.append(binding)
            _require_private_directory(binding.identity, code="cas_relative_directory_permissions_invalid")
            parent_descriptor = binding.descriptor
        try:
            yield tuple(bindings)
        finally:
            _verify_directory_bindings(tuple(bindings))
    except ContentAddressedStoreError:
        raise
    except OSError as error:
        raise ContentAddressedStoreError("cas_relative_directory_open_or_verify_failed") from error
    finally:
        for binding in reversed(bindings):
            with suppress(OSError):
                os.close(binding.descriptor)


@contextmanager
def _open_existing_relative_parent(
    root_descriptor: int,
    directory_names: tuple[str, ...],
    *,
    expected_owner_uid: int | None = None,
) -> Iterator[tuple[_DirectoryBindingV1, ...]]:
    """只打开已存在的摘要目录链，不让读取路径产生目录。"""

    bindings: list[_DirectoryBindingV1] = []
    parent_descriptor = root_descriptor
    try:
        for name in directory_names:
            binding = _open_existing_directory(parent_descriptor, name)
            bindings.append(binding)
            _require_private_directory(
                binding.identity,
                code="cas_relative_directory_permissions_invalid",
                expected_owner_uid=expected_owner_uid,
            )
            parent_descriptor = binding.descriptor
        try:
            yield tuple(bindings)
        finally:
            _verify_directory_bindings(tuple(bindings))
    except ContentAddressedStoreError:
        raise
    except OSError as error:
        raise ContentAddressedStoreError("cas_relative_directory_open_or_verify_failed") from error
    finally:
        for binding in reversed(bindings):
            with suppress(OSError):
                os.close(binding.descriptor)


def _open_existing_directory(parent_descriptor: int, name: str) -> _DirectoryBindingV1:
    """比较父目录名字和 O_NOFOLLOW 句柄后返回一层目录。"""

    named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    descriptor = os.open(
        name,
        _OPEN_DIRECTORY_FLAGS | _OPEN_NOFOLLOW | _OPEN_CLOEXEC,
        dir_fd=parent_descriptor,
    )
    try:
        opened = _require_directory(os.fstat(descriptor), code="cas_expected_directory")
        if not os.path.samestat(named, os.fstat(descriptor)):
            raise ContentAddressedStoreError("cas_directory_name_identity_mismatch")
        return _DirectoryBindingV1(parent_descriptor, name, descriptor, opened)
    except BaseException:
        os.close(descriptor)
        raise


def _require_directory(value: os.stat_result, *, code: str) -> _DirectoryIdentityV1:
    """要求真实目录并返回绑定字段。"""

    identity = _DirectoryIdentityV1.from_stat(value)
    if not stat.S_ISDIR(identity.mode):
        raise ContentAddressedStoreError(code)
    return identity


def _require_private_directory(
    identity: _DirectoryIdentityV1, *, code: str, expected_owner_uid: int | None = None,
) -> None:
    """要求目录归指定读取所有者或当前写入身份，权限逐位等于 0700。"""

    owner = _current_effective_uid() if expected_owner_uid is None else expected_owner_uid
    if identity.owner_uid != owner or stat.S_IMODE(identity.mode) != _DIRECTORY_MODE:
        raise ContentAddressedStoreError(code)


def _current_effective_uid() -> int:
    """返回内核用于本次文件创建和权限裁决的有效 UID。"""

    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise ContentAddressedStoreUnavailable("cas_effective_uid_unavailable")
    value = getter()
    if type(value) is not int or value < 0:
        raise ContentAddressedStoreUnavailable("cas_effective_uid_invalid")
    return value


def _require_ordinary_write_capacity_v1(descriptor: int, profile: StorageCapacityProfileV1) -> None:
    """新建目录或文件前裁决全局容量，保留 CAS 原有错误类型和失败清理通路。"""

    try:
        observe_directory_capacity_v1(descriptor, profile=profile).require_persistent_write()
    except StorageCapacityUnavailable as error:
        raise ContentAddressedStoreUnavailable(str(error)) from error


def _require_new_object_capacity(
    parent_descriptor: int,
    *,
    expected_size_bytes: int,
) -> None:
    """按目标文件系统可用块验证新对象分配量和固定 1 GiB 保留。"""

    try:
        filesystem = os.fstatvfs(parent_descriptor)
    except OSError as error:
        raise ContentAddressedStoreUnavailable("raw_cas_capacity_probe_unavailable") from error
    fragment_size = filesystem.f_frsize
    available_blocks = filesystem.f_bavail
    if (
        type(fragment_size) is not int
        or type(available_blocks) is not int
        or fragment_size <= 0
        or available_blocks < 0
    ):
        raise ContentAddressedStoreUnavailable("raw_cas_capacity_probe_invalid")
    new_allocated_bytes = ((expected_size_bytes + fragment_size - 1) // fragment_size) * fragment_size
    free_bytes = available_blocks * fragment_size
    if free_bytes < new_allocated_bytes + _CAS_PROJECT_RESERVE_BYTES:
        raise ContentAddressedStoreUnavailable("raw_cas_capacity_temporarily_unavailable")


def _verify_directory_bindings(bindings: tuple[_DirectoryBindingV1, ...]) -> None:
    """确认每个目录句柄和原父目录名字仍绑定同一目录。"""

    for binding in bindings:
        opened_stat = os.fstat(binding.descriptor)
        opened = _require_directory(opened_stat, code="cas_directory_identity_changed")
        named_stat = (
            os.stat("/", follow_symlinks=False)
            if binding.parent_descriptor is None
            else os.stat(
                binding.name,
                dir_fd=binding.parent_descriptor,
                follow_symlinks=False,
            )
        )
        if opened != binding.identity or not os.path.samestat(opened_stat, named_stat):
            raise ContentAddressedStoreError("cas_directory_identity_changed")


def _stat_optional(parent_descriptor: int, name: str) -> os.stat_result | None:
    """读取最终名字且不跟随链接；仅缺失返回 None。"""

    try:
        return os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ContentAddressedStoreError("cas_object_stat_failed") from error


def _require_source_identity(
    reader: StableObjectReaderPort,
    *,
    expected_size_bytes: int,
) -> _FileIdentityV1:
    """不只信任端口声明，直接核对来源描述符的普通、单链接和非稀疏身份。"""

    try:
        descriptor = reader.descriptor
        if type(descriptor) is not int or descriptor < 0:
            raise ContentAddressedStoreError("cas_source_descriptor_invalid")
        identity = _FileIdentityV1.from_stat(os.fstat(descriptor))
    except ContentAddressedStoreError:
        raise
    except (AttributeError, OSError) as error:
        raise ContentAddressedStoreError("cas_source_descriptor_unavailable") from error
    _require_regular_single_nonsparse(
        identity,
        expected_size_bytes=expected_size_bytes,
        code="cas_source_identity_invalid",
    )
    if reader.size_bytes != expected_size_bytes:
        raise ContentAddressedStoreError("cas_source_size_mismatch")
    return identity


def _verify_source_unchanged(
    reader: StableObjectReaderPort,
    expected: _FileIdentityV1,
) -> None:
    """要求端口复核成功且内核身份与第一次观察逐项相同。"""

    reader.verify_unchanged()
    try:
        current = _FileIdentityV1.from_stat(os.fstat(reader.descriptor))
    except (AttributeError, OSError) as error:
        raise ContentAddressedStoreError("cas_source_identity_unavailable") from error
    if current != expected:
        raise ContentAddressedStoreError("cas_source_changed_during_write")


def _require_regular_single_nonsparse(
    identity: _FileIdentityV1,
    *,
    expected_size_bytes: int,
    code: str,
) -> None:
    """拒绝特殊文件、硬链接、读取期间长度变化和无法证明完整分配的文件。"""

    if (
        not stat.S_ISREG(identity.mode)
        or identity.link_count != 1
        or identity.size_bytes != expected_size_bytes
        or identity.allocated_blocks is None
        or identity.allocated_blocks * 512 < identity.size_bytes
    ):
        raise ContentAddressedStoreError(code)


def _require_stored_file(
    identity: _FileIdentityV1,
    *,
    expected_size_bytes: int,
    code: str,
    expected_owner_uid: int | None = None,
) -> None:
    """核对指定读取所有者或当前写入身份，要求普通、单链接、非稀疏且为 0400。"""

    _require_regular_single_nonsparse(
        identity,
        expected_size_bytes=expected_size_bytes,
        code=code,
    )
    owner = _current_effective_uid() if expected_owner_uid is None else expected_owner_uid
    if identity.owner_uid != owner or stat.S_IMODE(identity.mode) != _STORED_FILE_MODE:
        raise ContentAddressedStoreError(code)


def _require_unnamed_stored_file(
    identity: _FileIdentityV1, *, expected_size_bytes: int, code: str,
) -> None:
    """匿名写入阶段要求零链接；复用最终对象的所有权、权限、长度与分配校验。"""

    if identity.link_count != 0:
        raise ContentAddressedStoreError(code)
    _require_stored_file(replace(identity, link_count=1), expected_size_bytes=expected_size_bytes, code=code)


def _iter_bounded_source(
    reader: StableObjectReaderPort,
    *,
    expected_size_bytes: int,
) -> Iterator[bytes]:
    """限制每个来源块和累计字节数，防止端口忽略有界读取请求。"""

    observed = 0
    try:
        chunks = reader.iter_chunks(chunk_size=_IO_CHUNK_BYTES)
        for chunk in chunks:
            if type(chunk) is not bytes or not chunk or len(chunk) > _IO_CHUNK_BYTES:
                raise ContentAddressedStoreError("cas_source_chunk_invalid")
            observed += len(chunk)
            if observed > expected_size_bytes:
                raise ContentAddressedStoreError("cas_source_larger_than_expected")
            yield chunk
    except ContentAddressedStoreError:
        raise
    except Exception as error:
        raise ContentAddressedStoreError("cas_source_stream_failed") from error
    if observed != expected_size_bytes:
        raise ContentAddressedStoreError("cas_source_shorter_than_expected")


def _write_source_to_descriptor(
    *,
    destination_descriptor: int,
    reader: StableObjectReaderPort,
    source_identity: _FileIdentityV1,
    expected_digest: str,
    expected_size_bytes: int,
) -> None:
    """一块在内存、处理短写并在完成后核对来源摘要和身份。"""

    _verify_source_unchanged(reader, source_identity)
    digest = hashlib.sha256()
    for chunk in _iter_bounded_source(reader, expected_size_bytes=expected_size_bytes):
        digest.update(chunk)
        view = memoryview(chunk)
        while view:
            written = os.write(destination_descriptor, view)
            if written <= 0:
                raise ContentAddressedStoreError("cas_temporary_short_write")
            view = view[written:]
    if "sha256:" + digest.hexdigest() != expected_digest:
        raise ContentAddressedStoreError("cas_source_digest_mismatch")
    _verify_source_unchanged(reader, source_identity)


def _create_unnamed_temporary(parent_descriptor: int) -> int:
    """在最终父目录打开可链接匿名 inode；不支持时拒绝写入，不退回有名临时文件。"""

    try:
        return os.open(".", os.O_RDWR | _OPEN_TMPFILE | _OPEN_CLOEXEC, 0o600, dir_fd=parent_descriptor)
    except OSError as error:
        raise ContentAddressedStoreUnavailable("cas_unnamed_temporary_unavailable") from error


def _compare_named_object_to_source(
    *,
    parent_descriptor: int,
    object_name: str,
    reader: StableObjectReaderPort,
    source_identity: _FileIdentityV1,
    expected_digest: str,
    expected_size_bytes: int,
) -> None:
    """从稳定目标句柄逐字节比较来源，并独立计算双方完整摘要。"""

    descriptor = -1
    try:
        named_before = os.stat(object_name, dir_fd=parent_descriptor, follow_symlinks=False)
        descriptor = os.open(
            object_name,
            os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_NONBLOCK,
            dir_fd=parent_descriptor,
        )
        opened_before_stat = os.fstat(descriptor)
        opened_before = _FileIdentityV1.from_stat(opened_before_stat)
        if not os.path.samestat(named_before, opened_before_stat):
            raise ContentAddressedStoreError("cas_object_name_identity_mismatch")
        _require_stored_file(
            opened_before,
            expected_size_bytes=expected_size_bytes,
            code="cas_existing_object_identity_invalid",
        )
        _compare_descriptor_to_source(
            descriptor=descriptor, expected_identity=opened_before, reader=reader,
            source_identity=source_identity, expected_digest=expected_digest,
            expected_size_bytes=expected_size_bytes,
        )
        opened_after_stat = os.fstat(descriptor)
        named_after = os.stat(object_name, dir_fd=parent_descriptor, follow_symlinks=False)
        if _FileIdentityV1.from_stat(opened_after_stat) != opened_before or not os.path.samestat(
            opened_after_stat, named_after
        ):
            raise ContentAddressedStoreError("cas_existing_object_changed_during_readback")
    except ContentAddressedStoreError:
        raise
    except OSError as error:
        raise ContentAddressedStoreError("cas_existing_object_open_or_read_failed") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _require_named_identity(
    parent_descriptor: int,
    name: str,
    expected: _FileIdentityV1,
    *,
    code: str,
) -> None:
    """要求父目录中的名字仍指向给定打开文件。"""

    named = _FileIdentityV1.from_stat(os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False))
    if named != expected:
        raise ContentAddressedStoreError(code)


def _compare_descriptor_to_source(
    *, descriptor: int, expected_identity: _FileIdentityV1, reader: StableObjectReaderPort,
    source_identity: _FileIdentityV1, expected_digest: str, expected_size_bytes: int,
) -> None:
    """独立回读完整字节与双方摘要，要求读取前后目标及来源身份均保持不变。"""

    if _FileIdentityV1.from_stat(os.fstat(descriptor)) != expected_identity:
        raise ContentAddressedStoreError("cas_existing_object_changed_during_readback")
    _verify_source_unchanged(reader, source_identity)
    source_digest = hashlib.sha256()
    stored_digest = hashlib.sha256()
    offset = 0
    for chunk in _iter_bounded_source(reader, expected_size_bytes=expected_size_bytes):
        stored_chunk = os.pread(descriptor, len(chunk), offset)
        if len(stored_chunk) != len(chunk) or stored_chunk != chunk:
            raise ContentAddressedStoreError("cas_existing_object_bytes_mismatch")
        source_digest.update(chunk)
        stored_digest.update(stored_chunk)
        offset += len(chunk)
    if os.pread(descriptor, 1, offset):
        raise ContentAddressedStoreError("cas_existing_object_larger_than_expected")
    expected_hex = expected_digest[7:]
    if source_digest.hexdigest() != expected_hex or stored_digest.hexdigest() != expected_hex:
        raise ContentAddressedStoreError("cas_existing_object_digest_mismatch")
    _verify_source_unchanged(reader, source_identity)
    if _FileIdentityV1.from_stat(os.fstat(descriptor)) != expected_identity:
        raise ContentAddressedStoreError("cas_existing_object_changed_during_readback")
