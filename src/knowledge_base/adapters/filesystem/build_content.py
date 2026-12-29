"""索引构建按目录身份读取正文，并流式持久化独立证据正文。"""

from __future__ import annotations

import hmac
import os
import secrets
import stat
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
)
from knowledge_base.adapters.filesystem.content_addressed_store import (
    ContentAddressedStoreError,
    PosixContentAddressedReadHandleV1,
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
    _FileIdentityV1,
    _open_absolute_directory_chain,
    _open_or_create_relative_parent,
    _require_private_directory,
    _require_regular_single_nonsparse,
)
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceContentCreateRequestV1,
    EvidenceContentWriteResultV1,
)
from knowledge_base.domain.build.build_input import BuildInputMaterialV1
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.ports.build_materials import (
    BuildMaterialContentHandlePort,
    EvidenceContentReadbackHandlePort,
)

__all__ = [
    "BuildContentStorageError",
    "BuildContentStorageUnavailable",
    "PosixBuildMaterialContentReaderV1",
    "PosixEvidenceContentCasV1",
]

_IO_CHUNK_BYTES: Final[int] = 65_536
_MAXIMUM_INPUT_CHUNK_BYTES: Final[int] = 1_048_576
_STAGING_FILE_MODE: Final[int] = 0o400
_OPEN_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_OPEN_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_OPEN_DIRECTORY: Final[int] = int(getattr(os, "O_DIRECTORY", 0))


class BuildContentStorageError(RuntimeError):
    """构建正文的身份、字节、摘要或清理结果不可信。"""


class BuildContentStorageUnavailable(BuildContentStorageError):
    """当前平台、目录或存储能力不足以安全完成正文操作。"""


class _BuildMaterialReadHandleV1(BuildMaterialContentHandlePort):
    """在通用 CAS 只读句柄上附加 PostgreSQL 材料身份。"""

    def __init__(
        self,
        *,
        opened: PosixContentAddressedReadHandleV1,
        material: BuildInputMaterialV1,
    ) -> None:
        self._opened = opened
        self._material = material

    @property
    def descriptor(self) -> int:
        """返回稳定 CAS 对象的只读描述符。"""

        return self._opened.descriptor

    @property
    def size_bytes(self) -> int:
        """返回目录与文件系统已经共同核对的正文长度。"""

        return self._opened.size_bytes

    @property
    def material_ref(self) -> str:
        """返回 PostgreSQL 构建输入指定的材料引用。"""

        return self._material.material_ref

    @property
    def canonical_document_ref(self) -> str:
        """返回材料所属的规范化文档引用。"""

        return self._material.canonical_document_ref

    @property
    def content_object_ref(self) -> str:
        """返回实际用于打开 CAS 对象的正文引用。"""

        return self._opened.content_ref

    @property
    def canonical_document_digest(self) -> bytes:
        """返回目录锁定的规范化文档对象摘要。"""

        return self._material.canonical_digest

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        """流式读取完整规范正文。"""

        yield from self._opened.iter_chunks(chunk_size=chunk_size)

    def iter_range_chunks(
        self,
        *,
        start_byte: int,
        end_byte_exclusive: int,
        chunk_size: int = _IO_CHUNK_BYTES,
    ) -> Iterator[bytes]:
        """按材料内具名半开范围读取证据正文。"""

        yield from self._opened.iter_range_chunks(
            start_byte=start_byte,
            end_byte_exclusive=end_byte_exclusive,
            chunk_size=chunk_size,
        )

    def verify_unchanged(self) -> None:
        """重新核对最终对象、名字和打开时身份。"""

        self._opened.verify_unchanged()


class PosixBuildMaterialContentReaderV1:
    """只按构建输入给出的正文摘要和长度打开空间专属 CAS。"""

    def __init__(self, store: PosixContentAddressedStore) -> None:
        """绑定已经限定到一个知识空间根的内容存储。

        参数:
            store（PosixContentAddressedStore）表示只能解析当前知识空间对象的 POSIX CAS。
        """

        if not isinstance(store, PosixContentAddressedStore):
            raise TypeError("build_material_content_store_invalid")
        self._store = store

    @contextmanager
    def open_content(
        self,
        *,
        material: BuildInputMaterialV1,
    ) -> Iterator[BuildMaterialContentHandlePort]:
        """打开目录指定对象；不存在、路径换绑或权限与登记值不一致都失败关闭。

        参数:
            material（BuildInputMaterialV1）表示 PostgreSQL 构建输入锁定的正文引用、长度和摘要。

        产出:
            BuildMaterialContentHandlePort: 仅产生一个绑定材料身份且退出时复核未变化的只读句柄。
        """

        if not isinstance(material, BuildInputMaterialV1):
            raise BuildContentStorageError("build_material_identity_invalid")
        try:
            with self._store.open(
                expected_digest=material.content_object_ref,
                expected_size_bytes=material.canonical_size_bytes,
            ) as opened:
                if opened.content_ref != material.content_object_ref:
                    raise BuildContentStorageError("build_material_content_ref_mismatch")
                handle = _BuildMaterialReadHandleV1(
                    opened=opened,
                    material=material,
                )
                handle.verify_unchanged()
                try:
                    yield handle
                finally:
                    handle.verify_unchanged()
        except BuildContentStorageError:
            raise
        except ContentAddressedStoreError as error:
            raise BuildContentStorageUnavailable("build_material_content_unavailable") from error


class _StagingReaderV1:
    """证据正文写入 CAS 前使用的单链接私有临时文件句柄。"""

    def __init__(
        self,
        *,
        descriptor: int,
        parent_descriptor: int,
        name: str,
        identity: _FileIdentityV1,
    ) -> None:
        self._descriptor = descriptor
        self._parent_descriptor = parent_descriptor
        self._name = name
        self._identity = identity

    @property
    def descriptor(self) -> int:
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        return self._identity.size_bytes

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        if type(chunk_size) is not int or not 1 <= chunk_size <= _MAXIMUM_INPUT_CHUNK_BYTES:
            raise BuildContentStorageError("evidence_staging_chunk_size_invalid")
        self.verify_unchanged()
        offset = 0
        try:
            while offset < self._identity.size_bytes:
                chunk = os.pread(
                    self._descriptor,
                    min(chunk_size, self._identity.size_bytes - offset),
                    offset,
                )
                if not chunk:
                    raise BuildContentStorageError("evidence_staging_short_read")
                offset += len(chunk)
                yield chunk
        except BuildContentStorageError:
            raise
        except OSError as error:
            raise BuildContentStorageError("evidence_staging_read_failed") from error
        self.verify_unchanged()

    def verify_unchanged(self) -> None:
        try:
            opened = os.fstat(self._descriptor)
            named = os.stat(
                self._name,
                dir_fd=self._parent_descriptor,
                follow_symlinks=False,
            )
            current = _FileIdentityV1.from_stat(opened)
            _require_regular_single_nonsparse(
                current,
                expected_size_bytes=self._identity.size_bytes,
                code="evidence_staging_identity_invalid",
            )
        except ContentAddressedStoreError as error:
            raise BuildContentStorageError("evidence_staging_identity_invalid") from error
        except OSError as error:
            raise BuildContentStorageError("evidence_staging_identity_unavailable") from error
        if (
            current != self._identity
            or not os.path.samestat(opened, named)
            or stat.S_IMODE(current.mode) != _STAGING_FILE_MODE
        ):
            raise BuildContentStorageError("evidence_staging_identity_changed")


class _EvidenceReadbackHandleV1(EvidenceContentReadbackHandlePort):
    """为通用 CAS 句柄附加证据正文摘要身份。"""

    def __init__(
        self,
        *,
        opened: PosixContentAddressedReadHandleV1,
        content_digest: bytes,
    ) -> None:
        self._opened = opened
        self._content_digest = content_digest

    @property
    def descriptor(self) -> int:
        return self._opened.descriptor

    @property
    def size_bytes(self) -> int:
        return self._opened.size_bytes

    @property
    def content_object_ref(self) -> str:
        return self._opened.content_ref

    @property
    def content_digest(self) -> bytes:
        return self._content_digest

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        yield from self._opened.iter_chunks(chunk_size=chunk_size)

    def verify_unchanged(self) -> None:
        self._opened.verify_unchanged()


class PosixEvidenceContentCasV1:
    """用领取目录内私有临时文件流式创建证据正文并独立重开核对。"""

    def __init__(
        self,
        *,
        store: PosixContentAddressedStore,
        capacity_profile: StorageCapacityProfileV1,
        staging_root: Path,
        monotonic_ns: object,
    ) -> None:
        """绑定空间 CAS、本次领取专属目录和同一单调时钟。

        参数:
            store（PosixContentAddressedStore）表示已限定到当前知识空间的内容寻址存储。
            capacity_profile（StorageCapacityProfileV1）表示与空间 CAS 相同的密封安装容量策略。
            staging_root（Path）表示本次领取独享且不得跨任务复用的绝对暂存目录。
            monotonic_ns（object）表示在写入与回读阶段核对绝对截止的可调用纳秒单调时钟。
        """

        if not isinstance(store, PosixContentAddressedStore):
            raise TypeError("evidence_content_store_invalid")
        if not isinstance(capacity_profile, StorageCapacityProfileV1):
            raise TypeError("evidence_content_capacity_profile_invalid")
        parts = PurePosixPath(staging_root.as_posix()).parts if isinstance(staging_root, Path) else ()
        if (
            not isinstance(staging_root, Path)
            or not is_host_absolute_path_v1(staging_root)
            or len(parts) < 2
            or any(component in {"", ".", ".."} for component in parts[1:])
        ):
            raise BuildContentStorageUnavailable("evidence_staging_root_invalid")
        if not callable(monotonic_ns):
            raise TypeError("evidence_content_clock_invalid")
        self._store = store
        self._capacity_profile = capacity_profile
        self._staging_root = staging_root
        self._monotonic_ns = monotonic_ns
        self._staged_objects: dict[tuple[str, str], int] = {}

    def _remember_staged(self, attempt_ref: str, digest: str, size: int) -> None:
        """仅记录本适配器刚完成耐久写入的对象位置，回读仍打开实际文件。"""
        if len(self._staged_objects) >= 256:
            self._staged_objects.clear()
        self._staged_objects[attempt_ref, digest] = size

    async def stage_material(
        self, *, attempt_ref: str, material: BuildInputMaterialV1,
        content: BuildMaterialContentHandlePort, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        """在现尝试 sha 树保留完整规范对象，不能只发布检索子段后丢失覆盖依据。

        参数:
            attempt_ref（str）表示当前已领取的构建尝试。
            material（BuildInputMaterialV1）表示目录锁定的原规范对象身份。
            content（BuildMaterialContentHandlePort）表示同次仍打开的稳定材料句柄。
            deadline（AbsoluteBuildDeadlineV1）表示原构建截止，不因复制延长。
        """
        require_uuidv7_v1(attempt_ref, field_name="attempt_ref")
        if (
            type(material) is not BuildInputMaterialV1
            or content.material_ref != material.material_ref
            or content.content_object_ref != material.content_object_ref
            or content.size_bytes != material.canonical_size_bytes
            or content.canonical_document_digest != material.canonical_digest
        ):
            raise BuildContentStorageError("canonical_material_publication_identity_invalid")
        deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
        content.verify_unchanged()
        self._stage_object(attempt_ref, material.content_object_ref, material.canonical_size_bytes, content)
        content.verify_unchanged()
        deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
        self._remember_staged(attempt_ref, material.content_object_ref, material.canonical_size_bytes)

    async def stage_sealed_content(
        self, *, attempt_ref: str, content_digest: str, size_bytes: int, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        """从空间 CAS 读取目录批准的分段字节，使用独立 inode 生成候选副本。"""
        require_uuidv7_v1(attempt_ref, field_name="attempt_ref")
        deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
        cached = self._staged_objects.get((attempt_ref, content_digest))
        if cached is not None:
            if cached != size_bytes:
                raise BuildContentStorageError("canonical_material_publication_identity_invalid")
            return
        with self._store.open(expected_digest=content_digest, expected_size_bytes=size_bytes) as opened:
            self._stage_object(attempt_ref, content_digest, size_bytes, opened)
            opened.verify_unchanged()
        deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
        self._remember_staged(attempt_ref, content_digest, size_bytes)

    def _stage_object(self, attempt_ref: str, content_digest: str, size_bytes: int,
                      reader: BuildMaterialContentHandlePort | PosixContentAddressedReadHandleV1) -> None:
        """在本次工作目录的受控摘要树写入或复核同一对象。"""
        with _open_absolute_directory_chain(self._staging_root) as roots:
            _require_private_directory(roots[-1].identity, code="evidence_staging_root_permissions_invalid")
            with _open_or_create_relative_parent(
                roots[-1].descriptor, ("canonical", attempt_ref), capacity_profile=self._capacity_profile,
            ):
                publication = PosixContentAddressedStore(
                    root=self._staging_root / "canonical" / attempt_ref,
                    path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
                    capacity_profile=self._capacity_profile,
                )
                publication.write(reader=reader, expected_digest=content_digest,
                                  expected_size_bytes=size_bytes)

    async def create_if_absent(
        self,
        *,
        request: BuildEvidenceContentCreateRequestV1,
        content_chunks: AsyncIterator[bytes],
    ) -> EvidenceContentWriteResultV1:
        """流式核对正文，在 CAS 中创建或验证同摘要对象。

        参数:
            request（BuildEvidenceContentCreateRequestV1）表示证据正文引用、摘要、长度和绝对截止。
            content_chunks（AsyncIterator[bytes]）表示按顺序覆盖完整证据正文的有界异步字节流。

        返回:
            EvidenceContentWriteResultV1: 与请求身份一致且已经创建或核验存在的 CAS 写入结果。
        """

        if not isinstance(request, BuildEvidenceContentCreateRequestV1):
            raise BuildContentStorageError("evidence_content_request_invalid")
        if not hasattr(content_chunks, "__aiter__"):
            raise BuildContentStorageError("evidence_content_stream_invalid")
        _require_posix_staging_runtime()
        self._require_deadline(request)
        try:
            with _open_absolute_directory_chain(self._staging_root) as root_bindings:
                root = root_bindings[-1]
                _require_private_directory(
                    root.identity,
                    code="evidence_staging_root_permissions_invalid",
                )
                self._store.observe_capacity().require_persistent_write()
                if self._staged_objects.get((request.attempt_ref, request.content_object_ref)) == request.size_bytes:
                    await self._verify_staged_content(request, content_chunks)
                else:
                    await self._publish_content(root.descriptor, request, content_chunks)
        except BuildContentStorageError:
            raise
        except ContentAddressedStoreError as error:
            raise BuildContentStorageUnavailable("evidence_content_store_unavailable") from error
        except OSError as error:
            raise BuildContentStorageUnavailable("evidence_content_staging_unavailable") from error
        return EvidenceContentWriteResultV1(
            evidence_unit_ref=request.evidence_unit_ref,
            content_object_ref=request.content_object_ref,
            content_digest=request.content_digest,
            size_bytes=request.size_bytes,
            created_or_verified=True,
        )

    async def _verify_staged_content(
        self, request: BuildEvidenceContentCreateRequestV1, content_chunks: AsyncIterator[bytes],
    ) -> None:
        """整个材料也是一个片段时，验证输入流并核对两份实际内容。"""
        await self._verify_content_stream(descriptor=None, request=request, content_chunks=content_chunks)
        publication = PosixContentAddressedStore(
            root=self._staging_root / "canonical" / request.attempt_ref,
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
            capacity_profile=self._capacity_profile,
        )
        for store in (self._store, publication):
            with store.open(
                expected_digest=request.content_object_ref, expected_size_bytes=request.size_bytes,
            ) as actual:
                digest = sha256()
                for block in actual.iter_chunks():
                    self._require_deadline(request)
                    digest.update(block)
                if digest.digest() != request.content_digest:
                    raise BuildContentStorageError("evidence_content_digest_mismatch")
        self._require_deadline(request)

    async def _publish_content(
        self, parent_descriptor: int, request: BuildEvidenceContentCreateRequestV1,
        content_chunks: AsyncIterator[bytes],
    ) -> None:
        """从经过校验的中转文件向空间 CAS 和本次独立候选各发布一份。"""
        name, descriptor = _create_staging_file(parent_descriptor)
        try:
            await self._verify_content_stream(
                descriptor=descriptor,
                request=request,
                content_chunks=content_chunks,
            )
            os.fchmod(descriptor, _STAGING_FILE_MODE)
            os.fsync(descriptor)
            identity = _FileIdentityV1.from_stat(os.fstat(descriptor))
            _require_regular_single_nonsparse(
                identity,
                expected_size_bytes=request.size_bytes,
                code="evidence_staging_identity_invalid",
            )
            reader = _StagingReaderV1(
                descriptor=descriptor,
                parent_descriptor=parent_descriptor,
                name=name,
                identity=identity,
            )
            reader.verify_unchanged()
            written = self._store.write(
                reader=reader,
                expected_digest=request.content_object_ref,
                expected_size_bytes=request.size_bytes,
            )
            if (
                written.content_ref != request.content_object_ref
                or written.digest != request.content_object_ref
                or written.size_bytes != request.size_bytes
            ):
                raise BuildContentStorageError("evidence_content_write_result_mismatch")
            # 同一已核验来源另行复制到尝试专属发布暂存；不链接 CAS inode。
            with _open_or_create_relative_parent(
                parent_descriptor, ("canonical", request.attempt_ref), capacity_profile=self._capacity_profile,
            ):
                publication_store = PosixContentAddressedStore(
                    root=self._staging_root / "canonical" / request.attempt_ref,
                    path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
                    capacity_profile=self._capacity_profile,
                )
                publication_store.write(
                    reader=reader,
                    expected_digest=request.content_object_ref,
                    expected_size_bytes=request.size_bytes,
                )
            self._require_deadline(request)
        finally:
            try:
                _remove_owned_staging_file(
                    parent_descriptor=parent_descriptor,
                    temporary_name=name,
                    temporary_descriptor=descriptor,
                )
            except ContentAddressedStoreError as error:
                raise BuildContentStorageError("evidence_staging_cleanup_failed") from error
            finally:
                os.close(descriptor)

    @asynccontextmanager
    async def open_readback(
        self,
        *,
        request: BuildEvidenceContentCreateRequestV1,
        write_result: EvidenceContentWriteResultV1,
    ) -> AsyncIterator[EvidenceContentReadbackHandlePort]:
        """独立重开写入对象，保持句柄到调用者完成完整摘要核对。

        参数:
            request（BuildEvidenceContentCreateRequestV1）表示本次证据正文的预期引用、长度与摘要。
            write_result（EvidenceContentWriteResultV1）表示同一次创建操作返回且待独立复核的结果。

        产出:
            EvidenceContentReadbackHandlePort: 仅产生一个重新打开并在退出时复核身份的只读句柄。
        """

        _require_request_write_result_match(request=request, write_result=write_result)
        self._require_deadline(request)
        try:
            with self._store.open(
                expected_digest=request.content_object_ref,
                expected_size_bytes=request.size_bytes,
            ) as opened:
                handle = _EvidenceReadbackHandleV1(
                    opened=opened,
                    content_digest=request.content_digest,
                )
                handle.verify_unchanged()
                try:
                    yield handle
                finally:
                    handle.verify_unchanged()
                    self._require_deadline(request)
        except BuildContentStorageError:
            raise
        except ContentAddressedStoreError as error:
            raise BuildContentStorageUnavailable("evidence_content_readback_unavailable") from error

    async def _verify_content_stream(
        self,
        *,
        descriptor: int | None,
        request: BuildEvidenceContentCreateRequestV1,
        content_chunks: AsyncIterator[bytes],
    ) -> None:
        """限制单块和累计长度，并核对完整正文摘要。"""

        digest = sha256()
        observed = 0
        async for chunk in content_chunks:
            self._require_deadline(request)
            if type(chunk) is not bytes or not chunk or len(chunk) > _MAXIMUM_INPUT_CHUNK_BYTES:
                raise BuildContentStorageError("evidence_content_chunk_invalid")
            observed += len(chunk)
            if observed > request.size_bytes:
                raise BuildContentStorageError("evidence_content_larger_than_declared")
            digest.update(chunk)
            if descriptor is not None:
                _write_all(descriptor, chunk)
        if observed != request.size_bytes:
            raise BuildContentStorageError("evidence_content_shorter_than_declared")
        if not hmac.compare_digest(digest.digest(), request.content_digest):
            raise BuildContentStorageError("evidence_content_digest_mismatch")
        self._require_deadline(request)

    def _require_deadline(
        self,
        request: BuildEvidenceContentCreateRequestV1,
    ) -> None:
        """每个可能阻塞的阶段前后核对同一绝对截止。"""

        try:
            now = self._monotonic_ns()
        except Exception as error:
            raise BuildContentStorageUnavailable("evidence_content_clock_unavailable") from error
        if type(now) is not int or now < 0:
            raise BuildContentStorageUnavailable("evidence_content_clock_invalid")
        request.deadline.remaining_seconds(monotonic_now_ns=now)


def _require_posix_staging_runtime() -> None:
    """证据正文临时文件只允许稳定 Linux dirfd 运行时。"""

    if (
        os.name != "posix"
        or not sys.platform.startswith("linux")
        or _OPEN_NOFOLLOW == 0
        or _OPEN_CLOEXEC == 0
        or _OPEN_DIRECTORY == 0
        or not hasattr(os, "pread")
        or not hasattr(os, "fchmod")
        or os.open not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or os.unlink not in os.supports_dir_fd
    ):
        raise BuildContentStorageUnavailable("evidence_content_posix_runtime_unavailable")


def _remove_owned_staging_file(
    *, parent_descriptor: int, temporary_name: str, temporary_descriptor: int,
) -> None:
    """只在尝试暂存名字仍指向本轮 inode 时删除并同步；不负责 CAS 发布对象。"""

    try:
        named = os.stat(temporary_name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not os.path.samestat(named, os.fstat(temporary_descriptor)):
        raise BuildContentStorageError("evidence_staging_name_not_owned")
    os.unlink(temporary_name, dir_fd=parent_descriptor)
    os.fsync(parent_descriptor)


def _create_staging_file(parent_descriptor: int) -> tuple[str, int]:
    """在本次领取目录内独占创建一个不可预测的读写临时文件。"""

    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | _OPEN_NOFOLLOW | _OPEN_CLOEXEC
    for _attempt in range(8):
        name = ".evidence-" + secrets.token_hex(16)
        try:
            descriptor = os.open(
                name,
                flags,
                0o600,
                dir_fd=parent_descriptor,
            )
        except FileExistsError:
            continue
        return name, descriptor
    raise BuildContentStorageUnavailable("evidence_staging_name_exhausted")


def _write_all(descriptor: int, value: bytes) -> None:
    """处理短写，确保一段证据字节完整落入临时文件。"""

    view = memoryview(value)
    try:
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise BuildContentStorageError("evidence_staging_short_write")
            view = view[written:]
    except BuildContentStorageError:
        raise
    except OSError as error:
        raise BuildContentStorageUnavailable("evidence_staging_write_failed") from error


def _require_request_write_result_match(
    *,
    request: BuildEvidenceContentCreateRequestV1,
    write_result: EvidenceContentWriteResultV1,
) -> None:
    """拒绝用其他证据单元的内容写入结果打开对象。"""

    if not isinstance(request, BuildEvidenceContentCreateRequestV1) or not isinstance(
        write_result,
        EvidenceContentWriteResultV1,
    ):
        raise BuildContentStorageError("evidence_content_readback_identity_invalid")
    if (
        write_result.evidence_unit_ref != request.evidence_unit_ref
        or write_result.content_object_ref != request.content_object_ref
        or write_result.content_digest != request.content_digest
        or write_result.size_bytes != request.size_bytes
        or write_result.created_or_verified is not True
    ):
        raise BuildContentStorageError("evidence_content_readback_identity_mismatch")
