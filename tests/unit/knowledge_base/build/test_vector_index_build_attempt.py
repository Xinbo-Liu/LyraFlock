"""向量索引构建应用编排的分页、批次、心跳和撤销边界测试。"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import TracebackType
from typing import Any, Self

import httpx2
import pytest

from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from knowledge_base.adapters.build.vector_reuse_reader import VerifiedBuildVectorReuseReaderV1
from knowledge_base.adapters.postgres.contract import PostgresStatementRejectedError
from knowledge_base.adapters.qdrant.client import FixedQdrantBuildClientV1
from knowledge_base.adapters.qdrant.point_protocol import qdrant_point_write_digest_v1
from knowledge_base.adapters.qdrant.protocol import ValidatedQdrantWriterJwtV1
from knowledge_base.application.build import vector_index_attempt
from knowledge_base.application.build.vector_index_attempt import (
    BuildAttemptRunRequestV1,
    VectorIndexBuildAttemptFailed,
    VectorIndexBuildAttemptRunnerV1,
    VectorIndexBuildAttemptStateUnknown,
    VectorIndexBuildRevokeRequestFailed,
    _embedding_input,
    _evidence_row,
    _PersistedEvidenceUnitV1,
    _require_content_matches_material,
    _vector_point,
)
from knowledge_base.domain.build.build_attempts import (
    BuildAttemptClaimV1,
    BuildAttemptFailureStateV1,
    BuildAttemptPhaseResultV1,
)
from knowledge_base.domain.build.build_broker import KnowledgeBuildIdentityContextBindingV1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceByteRangeV1,
    BuildEvidenceContentCreateRequestV1,
    BuildEvidenceTokenRangeV1,
    BuildEvidenceUnitDraftV1,
    EvidenceContentWriteResultV1,
)
from knowledge_base.domain.build.build_input import (
    CANONICAL_MATERIAL_MAXIMUM_BYTES_V1,
    BuildInputBindingV1,
    BuildInputMaterialV1,
    BuildInputPageV1,
)
from knowledge_base.domain.build.build_reuse import (
    BuildReuseBaseV1,
    BuildReuseReasonV1,
    BuildReuseSummaryV1,
    BuildVectorReuseResultV1,
    SealedFileCopyBatchV1,
    SealedFilePointV1,
)
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.build.vector_build import (
    AbsoluteBuildDeadlineV1,
    BuildAttemptIdentityV1,
    DenseVectorV1,
    DocumentEmbeddingBatchV1,
    DocumentEmbeddingInputV1,
    DocumentEmbeddingResultV1,
    VectorBatchWriteResultV1,
    VectorBuildIntegrityError,
    VectorWriteBatchRequestV1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1, StorageCapacityUnavailable
from knowledge_base.domain.governance.outbox import QdrantControlActionV1
from knowledge_base.ports.build_attempts import BuildAttemptWriteRejected
from knowledge_base.ports.build_materials import (
    BuildMaterialContentHandlePort,
    EvidenceContentReadbackHandlePort,
)
from knowledge_base.ports.build_reuse import BuildVectorReuseReaderPort
from tests.unit.knowledge_base._storage_capacity_test_support import MutableStorageCapacityV1

_UUID7_TIMESTAMP = 0x0198F0A12345
_STARTED_AT = datetime(2026, 8, 31, 0, 0, tzinfo=UTC)
_VECTOR = DenseVectorV1(values=(1.0,) + (0.0,) * 1023, dimension=1024)
_SCHEMA_DIGEST = "sha256:" + "91" * 32


def _uuid7(sequence: int) -> str:
    """生成规范、稳定且可按 sequence 排序的 UUIDv7。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _digest(value: bytes) -> str:
    """生成带算法前缀的测试摘要。"""

    return "sha256:" + sha256(value).hexdigest()


def _evidence_text(material_sequence: int, ordinal: int) -> str:
    """返回测试规范正文中的一个可稳定定位证据段。"""

    return f"材料 {material_sequence} 的证据 {ordinal}"


def _canonical_content(material_sequence: int, *, duplicate_text: bool = False) -> bytes:
    """形成足够覆盖测试最大分段数的规范 UTF-8 正文。"""

    return "\n".join(
        "重复证据" if duplicate_text else _evidence_text(material_sequence, ordinal) for ordinal in range(1, 33)
    ).encode()


def _evidence_byte_range(
    material_sequence: int,
    ordinal: int,
    *,
    duplicate_text: bool = False,
) -> BuildEvidenceByteRangeV1:
    """按规范正文原始 UTF-8 字节计算一个具名半开区间。"""

    def text_at(item_ordinal: int) -> str:
        return "重复证据" if duplicate_text else _evidence_text(material_sequence, item_ordinal)

    preceding = sum(len(text_at(previous).encode()) + 1 for previous in range(1, ordinal))
    size = len(text_at(ordinal).encode())
    return BuildEvidenceByteRangeV1(start_byte=preceding, end_byte_exclusive=preceding + size)


class _Clock:
    """由测试显式推进、不会随机器负载漂移的单调时钟。"""

    def __init__(self, value: int = 1_000_000_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value


class _RealtimeClock(_Clock):
    """把真实单调流逝映射到稳定非零基点，用于数据库截止测试。"""

    def __init__(self) -> None:
        super().__init__()
        self._started_ns = time.monotonic_ns()

    def __call__(self) -> int:
        return self.value + time.monotonic_ns() - self._started_ns


def _claim(*, heartbeat: int = 1_000_000_000) -> BuildAttemptClaimV1:
    """建立数据库已领取且拥有隔离集合和凭据的任务。"""

    space_ref = _uuid7(1)
    attempt_ref = _uuid7(2)
    return BuildAttemptClaimV1(
        identity=BuildAttemptIdentityV1(
            space_ref=space_ref,
            attempt_ref=attempt_ref,
            collection_ref=f"kb_{space_ref.replace('-', '')}_{attempt_ref.replace('-', '')}",
            writer_credential_ref=_uuid7(3),
            started_at=_STARTED_AT,
            credential_expires_at=_STARTED_AT + timedelta(hours=24),
            worker_start_ref=_uuid7(4),
            state="running",
        ),
        knowledge_version_ref=_uuid7(5),
        created_operation_ref=_uuid7(6),
        heartbeat_boottime_ns=heartbeat,
    )


def _phase(claim: BuildAttemptClaimV1, *, state: str) -> BuildAttemptPhaseResultV1:
    """按当前 claim 形成数据库阶段结果。"""

    return BuildAttemptPhaseResultV1(
        space_ref=claim.identity.space_ref,
        attempt_ref=claim.identity.attempt_ref,
        knowledge_version_ref=claim.knowledge_version_ref,
        state=state,
        collection_ref=claim.identity.collection_ref,
        writer_credential_ref=claim.identity.writer_credential_ref,
        credential_expires_at=claim.identity.credential_expires_at,
        worker_start_ref=claim.identity.worker_start_ref,
        heartbeat_boottime_ns=claim.heartbeat_boottime_ns,
        retrieval_manifest_ref=None,
        failure_code=None,
        created_operation_ref=claim.created_operation_ref,
        started_at=claim.identity.started_at,
        finished_at=None,
    )


def _binding(claim: BuildAttemptClaimV1, *, marker: int = 1) -> BuildInputBindingV1:
    """建立所有分页必须逐字段相同的固定输入身份。"""

    return BuildInputBindingV1(
        source_snapshot_ref="sha256:" + f"{marker:02x}" * 32,
        build_input_digest=bytes([marker]) * 32,
        built_access_revision=7,
        operation_accepted_at=_STARTED_AT,
        knowledge_version_ref=claim.knowledge_version_ref,
    )


def _authority_binding(claim: BuildAttemptClaimV1) -> KnowledgeBuildIdentityContextBindingV1:
    """把密封任务字段与数据库领取/输入夹具绑定为同一身份。"""

    binding = _binding(claim)
    return KnowledgeBuildIdentityContextBindingV1(
        operation_ref=claim.created_operation_ref,
        space_ref=claim.identity.space_ref,
        knowledge_version_ref=claim.knowledge_version_ref,
        attempt_ref=claim.identity.attempt_ref,
        source_snapshot_ref=binding.source_snapshot_ref,
        build_input_digest="sha256:" + binding.build_input_digest.hex(),
        built_access_revision=binding.built_access_revision,
        collection_ref=claim.identity.collection_ref,
        writer_credential_ref=claim.identity.writer_credential_ref,
        credential_expires_at=claim.identity.credential_expires_at,
        qdrant_setup_tasks={
            QdrantControlActionV1.BUILD_COLLECTION_CREATE.value: _uuid7(7),
            QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value: _uuid7(8),
        },
    )


def _material(sequence: int, *, duplicate_text: bool = False) -> BuildInputMaterialV1:
    """建立一项已在操作接受时点授权的规范材料。"""

    material_ref = _uuid7(1_000 + sequence)
    material_sequence = uuid.UUID(material_ref).int & 0xFFFF
    canonical_content = _canonical_content(material_sequence, duplicate_text=duplicate_text)
    return BuildInputMaterialV1(
        material_ref=material_ref,
        source_ref=_uuid7(2_000 + sequence),
        source_version_ref=_uuid7(3_000 + sequence),
        source_version_digest=bytes([sequence % 251 + 1]) * 32,
        rights_effective_at=_STARTED_AT - timedelta(days=1),
        rights_expires_at=_STARTED_AT + timedelta(days=1),
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
        source_label=f"来源 {sequence}",
        version_label="v1",
        classification_ref="organization_private",
        canonical_document_ref=_uuid7(4_000 + sequence),
        content_object_ref=_digest(canonical_content),
        canonical_digest=bytes([sequence % 251 + 1]) * 32,
        canonical_size_bytes=len(canonical_content),
        material_kind="prose",
        stable_locator_ref=f"page:{sequence}",
        material_content_digest=sha256(canonical_content).digest(),
        material_derivation_digest=bytes([(sequence + 2) % 251 + 1]) * 32,
        material_metadata={},
        acl_policy_ref=_uuid7(5_000 + sequence),
        acl_policy_version=1,
    )


def _pages(
    claim: BuildAttemptClaimV1,
    *,
    material_count: int,
    duplicate_text: bool = False,
) -> tuple[BuildInputPageV1, ...]:
    """按固定 256 项分页形成完整输入。"""

    binding = _binding(claim)
    materials = tuple(_material(index, duplicate_text=duplicate_text) for index in range(1, material_count + 1))
    result: list[BuildInputPageV1] = []
    for start in range(0, len(materials), 256):
        page_materials = materials[start : start + 256]
        next_ref = page_materials[-1].material_ref if len(page_materials) == 256 else None
        result.append(
            BuildInputPageV1(
                binding=binding,
                materials=page_materials,
                next_after_material_ref=next_ref,
            )
        )
    return tuple(result)


class _Authority:
    """记录领取和续持，并可模拟身份与授权状态未知。"""

    def __init__(self, claim: BuildAttemptClaimV1, *, block_claim: bool = False) -> None:
        self.claim_value = claim
        self.block_claim = block_claim
        self.claim_calls = 0
        self.heartbeats: list[int] = []
        self.heartbeat_error: Exception | None = None
        self.heartbeat_seen = asyncio.Event()
        self.claim_started = asyncio.Event()

    async def claim(
        self,
        *,
        space_ref: str,
        attempt_ref: str,
        worker_start_ref: str,
        heartbeat_boottime_ns: int,
    ) -> BuildAttemptClaimV1:
        if self.block_claim:
            self.claim_started.set()
            await asyncio.Event().wait()
            raise AssertionError("blocked claim unexpectedly resumed")
        assert (space_ref, attempt_ref, worker_start_ref) == (
            self.claim_value.identity.space_ref,
            self.claim_value.identity.attempt_ref,
            self.claim_value.identity.worker_start_ref,
        )
        self.claim_value = replace(
            self.claim_value,
            heartbeat_boottime_ns=heartbeat_boottime_ns,
        )
        self.claim_calls += 1
        return self.claim_value

    async def heartbeat(
        self,
        *,
        claim: BuildAttemptClaimV1,
        heartbeat_boottime_ns: int,
    ) -> BuildAttemptClaimV1:
        assert claim == self.claim_value
        self.heartbeats.append(heartbeat_boottime_ns)
        if self.heartbeat_error is not None:
            raise self.heartbeat_error
        self.claim_value = replace(claim, heartbeat_boottime_ns=heartbeat_boottime_ns)
        self.heartbeat_seen.set()
        return self.claim_value


class _Completion:
    """记录逐批证据与两类撤销，并拒绝应用调用最终化动作。"""

    def __init__(self, *, blocked_phase: str | None = None) -> None:
        self.blocked_phase = blocked_phase
        self.blocked_phase_started = asyncio.Event()
        self.appended: list[tuple[Mapping[str, object], ...]] = []
        self.success_claims: list[BuildAttemptClaimV1] = []
        self.failure_calls: list[tuple[BuildAttemptClaimV1, str]] = []
        self.known_evidence_materials: dict[str, str] = {}
        self.reuse_summaries: list[BuildReuseSummaryV1] = []

    async def append_file_receipts(self, *, claim: BuildAttemptClaimV1, receipts: Mapping[str, str]) -> None:
        raise AssertionError("此次构建没有文件级复用点")

    async def register_publication(
        self, *, claim: BuildAttemptClaimV1, publication_ref: str, objects: Sequence[CasPublicationObjectV1]
    ) -> None:
        assert claim and publication_ref and objects
        await self._block_if_requested("publication")

    async def append_evidence_batch(
        self,
        *,
        claim: BuildAttemptClaimV1,
        evidence_units: Sequence[Mapping[str, object]],
        publication_ref: str,
        reuse_summary: BuildReuseSummaryV1,
    ) -> BuildAttemptPhaseResultV1:
        await self._block_if_requested("append")
        batch = tuple(evidence_units)
        batch_materials = {str(row["evidence_unit_ref"]): str(row["material_ref"]) for row in batch}
        available_materials = self.known_evidence_materials | batch_materials
        for row in batch:
            parent_ref = row.get("parent_unit_ref")
            if parent_ref is not None and available_materials.get(str(parent_ref)) != str(row["material_ref"]):
                raise RuntimeError("database parent foreign key rejected")
        self.appended.append(batch)
        self.reuse_summaries.append(reuse_summary)
        self.known_evidence_materials.update(batch_materials)
        return _phase(claim, state="running")

    async def request_success_revoke(
        self,
        *,
        claim: BuildAttemptClaimV1,
        non_retrievable_segments: tuple[object, ...] = (),
    ) -> BuildAttemptPhaseResultV1:
        await self._block_if_requested("success_revoke")
        self.success_claims.append(claim)
        assert non_retrievable_segments == ()
        return _phase(claim, state="revoking")

    async def request_failure_revoke(
        self,
        *,
        claim: BuildAttemptClaimV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        await self._block_if_requested("failure_revoke")
        self.failure_calls.append((claim, failure_code))
        return _phase(claim, state="revoking")

    async def request_finalization_failure(
        self, *, claim: BuildAttemptClaimV1, failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        """工作器不可调用控制面的收尾失败追加，误调用立即使本组测试失败。"""
        raise AssertionError("工作器不得调用控制面收尾失败动作")

    async def _block_if_requested(self, phase: str) -> None:
        """让指定数据库阶段保持未返回，供绝对截止根因测试使用。"""

        if self.blocked_phase == phase:
            self.blocked_phase_started.set()
            await asyncio.Event().wait()

    async def finalize_success(
        self,
        *,
        claim: BuildAttemptClaimV1,
        retrieval_manifest: Mapping[str, object],
        freshness_snapshot: Mapping[str, object],
        index_finalization_record: Mapping[str, object],
    ) -> BuildAttemptPhaseResultV1:
        raise AssertionError("应用编排不得直接成功最终化")

    async def finalize_failure(
        self,
        *,
        claim: BuildAttemptClaimV1,
        terminal_state: BuildAttemptFailureStateV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        raise AssertionError("应用编排不得直接失败最终化")


class _InputReader:
    """严格核对分页游标和 claim 派生的三项读取身份。"""

    def __init__(self, pages: tuple[BuildInputPageV1, ...], claim: BuildAttemptClaimV1) -> None:
        self.pages = pages
        self.claim = claim
        self.calls: list[str | None] = []

    async def read_page(
        self,
        *,
        operation_ref: str,
        attempt_ref: str,
        worker_start_ref: str,
        after_material_ref: str | None = None,
    ) -> BuildInputPageV1 | None:
        assert (operation_ref, attempt_ref, worker_start_ref) == (
            self.claim.created_operation_ref,
            self.claim.identity.attempt_ref,
            self.claim.identity.worker_start_ref,
        )
        index = len(self.calls)
        expected_after = None if index == 0 else self.pages[index - 1].next_after_material_ref
        assert after_material_ref == expected_after
        self.calls.append(after_material_ref)
        return None if index >= len(self.pages) else self.pages[index]


class _ContentHandle:
    """实现稳定 FD 句柄和材料身份的进程内边界替身。"""

    descriptor = 11

    def __init__(
        self,
        material: BuildInputMaterialV1,
        *,
        corrupt_bytes: bool = False,
        duplicate_text: bool = False,
    ) -> None:
        self.material_ref = material.material_ref
        self.canonical_document_ref = material.canonical_document_ref
        self.content_object_ref = material.content_object_ref
        self.canonical_document_digest = material.canonical_digest
        self.size_bytes = material.canonical_size_bytes
        material_sequence = uuid.UUID(material.material_ref).int & 0xFFFF
        canonical_content = _canonical_content(material_sequence, duplicate_text=duplicate_text)
        if corrupt_bytes:
            canonical_content = bytes([canonical_content[0] ^ 1]) + canonical_content[1:]
        self._content = canonical_content
        self.verify_count = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        assert chunk_size > 0
        for offset in range(0, len(self._content), chunk_size):
            yield self._content[offset : offset + chunk_size]

    def iter_range_chunks(
        self,
        *,
        start_byte: int,
        end_byte_exclusive: int,
        chunk_size: int = 65_536,
    ) -> Iterator[bytes]:
        """按指定半开范围模拟不改变共享偏移的 ``pread``。"""

        assert 0 <= start_byte < end_byte_exclusive <= len(self._content)
        assert chunk_size > 0
        for offset in range(start_byte, end_byte_exclusive, chunk_size):
            yield self._content[offset : min(offset + chunk_size, end_byte_exclusive)]

    def verify_unchanged(self) -> None:
        self.verify_count += 1


class _ContentReader:
    """只按材料打开对应的稳定规范正文。"""

    def __init__(self, *, corrupt_bytes: bool = False, duplicate_text: bool = False) -> None:
        self.corrupt_bytes = corrupt_bytes
        self.duplicate_text = duplicate_text

    def open_content(
        self,
        *,
        material: BuildInputMaterialV1,
    ) -> AbstractContextManager[BuildMaterialContentHandlePort]:
        return _ContentHandle(
            material,
            corrupt_bytes=self.corrupt_bytes,
            duplicate_text=self.duplicate_text,
        )


def test_parent_rejects_oversized_material_before_reading_content() -> None:
    """父进程在分段、网络和正文迭代前独立执行 8 MiB 上限。"""

    material = _material(1)
    object.__setattr__(
        material,
        "canonical_size_bytes",
        CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 + 1,
    )
    content = _ContentHandle(material)
    iter_calls: list[None] = []

    def forbidden_iter(*, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        del chunk_size
        iter_calls.append(None)
        yield b"forbidden"

    # 故障注入替身：替换内容迭代器以证明失败路径不会读取分块。
    content.iter_chunks = forbidden_iter  # type: ignore[method-assign]

    with pytest.raises(VectorBuildIntegrityError, match="vector_build_material_size_limit_exceeded"):
        _require_content_matches_material(content, material=material)

    assert iter_calls == []


class _EvidenceContentReadback:
    """模拟 CAS 按对象引用独立重开的稳定只读句柄。"""

    descriptor = 12

    def __init__(self, request: BuildEvidenceContentCreateRequestV1, content: bytes) -> None:
        self.content_object_ref = request.content_object_ref
        self.content_digest = request.content_digest
        self.size_bytes = len(content)
        self._content = content
        self.verify_count = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        assert chunk_size > 0
        for offset in range(0, len(self._content), chunk_size):
            yield self._content[offset : offset + chunk_size]

    def verify_unchanged(self) -> None:
        self.verify_count += 1


class _EvidenceContentStore:
    """记录 create-if-absent 请求，并允许同摘要正文安全去重。"""

    def __init__(self, *, corrupt_readback: bool = False) -> None:
        self.corrupt_readback = corrupt_readback
        self.requests: list[BuildEvidenceContentCreateRequestV1] = []
        self.objects: dict[str, bytes] = {}
        self.readback_refs: list[str] = []

    async def stage_sealed_content(
        self, *, attempt_ref: str, content_digest: str, size_bytes: int, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        assert attempt_ref and deadline.monotonic_deadline_ns > 0
        assert len(self.objects[content_digest]) == size_bytes

    async def stage_material(
        self, *, attempt_ref: str, material: BuildInputMaterialV1,
        content: BuildMaterialContentHandlePort, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        assert attempt_ref and deadline.monotonic_deadline_ns > 0
        raw = b"".join(content.iter_chunks())
        assert len(raw) == material.canonical_size_bytes
        assert sha256(raw).digest() == material.material_content_digest
        content.verify_unchanged()

    async def create_if_absent(
        self,
        *,
        request: BuildEvidenceContentCreateRequestV1,
        content_chunks: AsyncIterator[bytes],
    ) -> EvidenceContentWriteResultV1:
        chunks = bytearray()
        async for chunk in content_chunks:
            chunks.extend(chunk)
        content = bytes(chunks)
        assert len(content) == request.size_bytes
        assert sha256(content).digest() == request.content_digest
        existing = self.objects.setdefault(request.content_object_ref, content)
        if existing != content:
            raise RuntimeError("CAS content conflict")
        self.requests.append(request)
        return EvidenceContentWriteResultV1(
            evidence_unit_ref=request.evidence_unit_ref,
            content_object_ref=request.content_object_ref,
            content_digest=request.content_digest,
            size_bytes=request.size_bytes,
            created_or_verified=True,
        )

    def open_readback(
        self,
        *,
        request: BuildEvidenceContentCreateRequestV1,
        write_result: EvidenceContentWriteResultV1,
    ) -> AbstractAsyncContextManager[EvidenceContentReadbackHandlePort]:
        assert write_result.content_object_ref == request.content_object_ref
        self.readback_refs.append(request.content_object_ref)
        content = self.objects[request.content_object_ref]
        if self.corrupt_readback:
            content = bytes([content[0] ^ 1]) + content[1:]
        return _EvidenceContentReadback(request, content)


class _EvidenceBuilder:
    """生成指定数量、完整绑定当前任务的测试证据单元。"""

    def __init__(
        self,
        *,
        units_per_material: int = 1,
        mismatch_binding: bool = False,
        parent_by_ordinal: Mapping[int, int] | None = None,
        duplicate_text: bool = False,
        mismatch_parent_locator: bool = False,
    ) -> None:
        self.units_per_material = units_per_material
        self.mismatch_binding = mismatch_binding
        self.parent_by_ordinal = dict(parent_by_ordinal or {})
        self.duplicate_text = duplicate_text
        self.mismatch_parent_locator = mismatch_parent_locator

    async def iter_units(
        self,
        *,
        claim: BuildAttemptClaimV1,
        binding: BuildInputBindingV1,
        material: BuildInputMaterialV1,
        content: BuildMaterialContentHandlePort,
    ) -> AsyncIterator[BuildEvidenceUnitDraftV1]:
        assert content.material_ref == material.material_ref
        material_sequence = uuid.UUID(material.material_ref).int & 0xFFFF
        units: list[BuildEvidenceUnitDraftV1] = []
        for ordinal in range(1, self.units_per_material + 1):
            text = "重复证据" if self.duplicate_text else _evidence_text(material_sequence, ordinal)
            parent_ordinal = self.parent_by_ordinal.get(ordinal)
            units.append(
                BuildEvidenceUnitDraftV1(
                    evidence_unit_ref=_uuid7(20_000 + material_sequence * 32 + ordinal),
                    parent_unit_ref=(
                        None if parent_ordinal is None else _uuid7(20_000 + material_sequence * 32 + parent_ordinal)
                    ),
                    space_ref=claim.identity.space_ref,
                    material_ref=material.material_ref,
                    knowledge_version_ref=claim.knowledge_version_ref,
                    attempt_ref=claim.identity.attempt_ref,
                    worker_start_ref=claim.identity.worker_start_ref,
                    source_snapshot_ref=(
                        "sha256:" + "ee" * 32
                        if self.mismatch_binding
                        else binding.source_snapshot_ref
                    ),
                    build_input_digest=binding.build_input_digest,
                    unit_ordinal=ordinal - 1,
                    unit_kind="passage",
                    stable_locator_ref=f"{material.stable_locator_ref}/chunk:{ordinal}",
                    parent_stable_locator_ref=(
                        "page:wrong"
                        if self.mismatch_parent_locator
                        else material.stable_locator_ref
                    ),
                    token_range=BuildEvidenceTokenRangeV1(
                        start_token=(ordinal - 1) * 8,
                        end_token_exclusive=ordinal * 8,
                    ),
                    content_byte_range=_evidence_byte_range(
                        material_sequence,
                        ordinal,
                        duplicate_text=self.duplicate_text,
                    ),
                    text=text,
                    content_digest=sha256(text.encode()).digest(),
                    token_count=8, source_ref=material.source_ref,
                )
            )
        for unit in units:
            await asyncio.sleep(0)
            yield unit


def test_table_embedding_and_lexical_point_keep_source_identity_separate() -> None:
    """实际写点复用文档嵌入输入，但存储与目录仍指向完整原编码。"""
    claim = _claim()
    page = _pages(claim, material_count=1)[0]
    material = page.materials[0]

    async def draft() -> BuildEvidenceUnitDraftV1:
        async for item in _EvidenceBuilder().iter_units(
            claim=claim, binding=page.binding, material=material, content=_ContentHandle(material),
        ):
            return item
        raise AssertionError("fixture draft missing")

    raw = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data", "sheet_ordinal": 1, "row_start": 2, "row_end": 2,
        "column_start": 1, "column_end": 1,
        "headers": [["A1", "context", None, "builtin:0", False, 1, 1]],
        "cells": [["A2", "0007", None, "builtin:0", False, 1, 1]],
    })
    unit = replace(asyncio.run(draft()), unit_kind="table", text=raw.decode(), content_digest=sha256(raw).digest(),
                   content_byte_range=BuildEvidenceByteRangeV1(0, len(raw)))
    projected = _embedding_input(unit)
    assert projected.text == "Data\n0007" and projected.dense_input_digest == _digest(b"Data\n0007")
    persisted = _PersistedEvidenceUnitV1(unit, _digest(raw), _digest(b"relations"))
    result = DocumentEmbeddingResultV1(unit.evidence_unit_ref, projected.dense_input_digest, _VECTOR)
    point = _vector_point(persisted, result=result, input_text=projected.text, claim=claim)
    assert point.lexical_text == projected.text
    assert point.lexical_input_digest == point.dense_input_digest != persisted.content_object_ref
    assert persisted.draft.text.encode() == raw and persisted.draft.content_digest == sha256(raw).digest()
    row = _evidence_row(persisted, claim=claim, point_write_digest=_digest(b"point"),
                        retrieval_input_digest=projected.dense_input_digest)
    assert row["retrieval_input_digest_hex"] == sha256(b"Data\n0007").hexdigest()
    assert row["content_digest_hex"] == sha256(raw).hexdigest()


class _ReuseReader:
    """按测试指定的间隔命中向量，默认覆盖首次完整构建。"""

    sealed: tuple[SealedFilePointV1, ...] = ()

    def __init__(self, every: int = 0) -> None:
        self.every = every

    async def sealed_points(self, claim: BuildAttemptClaimV1) -> AsyncIterator[SealedFilePointV1]:
        for point in self.sealed:
            yield point

    async def read_batch(
        self, *, claim: BuildAttemptClaimV1, units: tuple[BuildEvidenceUnitDraftV1, ...],
        inputs: tuple[DocumentEmbeddingInputV1, ...], deadline: AbsoluteBuildDeadlineV1,
    ) -> tuple[BuildVectorReuseResultV1, ...]:
        assert claim and units and deadline
        return tuple(
            BuildVectorReuseResultV1(item.evidence_unit_ref, BuildReuseReasonV1.REUSED, _VECTOR)
            if self.every and index % self.every == 0
            else BuildVectorReuseResultV1(item.evidence_unit_ref, BuildReuseReasonV1.MATERIAL_CHANGED)
            for index, item in enumerate(inputs)
        )


class _Embedding:
    """按需等待或推进时钟后返回同序固定向量。"""

    def __init__(
        self,
        *,
        after_call: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.batches: list[DocumentEmbeddingBatchV1] = []
        self.after_call = after_call
        self.started = asyncio.Event()

    async def embed_documents(
        self,
        batch: DocumentEmbeddingBatchV1,
    ) -> tuple[DocumentEmbeddingResultV1, ...]:
        self.batches.append(batch)
        self.started.set()
        if self.after_call is not None:
            await self.after_call()
        return tuple(
            DocumentEmbeddingResultV1(
                evidence_unit_ref=item.evidence_unit_ref,
                dense_input_digest=item.dense_input_digest,
                vector=_VECTOR,
            )
            for item in batch.items
        )


class _Writer:
    """记录供应商中立请求并返回与本批精确对应的写入结果。"""

    def __init__(
        self,
        *,
        after_call: Callable[[], Awaitable[None]] | None = None,
        schema_digests: Sequence[str] = (_SCHEMA_DIGEST,),
    ) -> None:
        self.requests: list[VectorWriteBatchRequestV1] = []
        self.after_call = after_call
        self.schema_digests = tuple(schema_digests)

    async def copy_sealed(self, batch: SealedFileCopyBatchV1) -> tuple[str, tuple[str, ...]]:
        raise AssertionError("此次构建没有文件级复用点")

    async def write_batch(self, request: VectorWriteBatchRequestV1) -> VectorBatchWriteResultV1:
        self.requests.append(request)
        if self.after_call is not None:
            await self.after_call()
        index = min(len(self.requests) - 1, len(self.schema_digests) - 1)
        return VectorBatchWriteResultV1(
            attempt_ref=request.attempt.attempt_ref,
            collection_ref=request.attempt.collection_ref,
            point_refs=tuple(point.evidence_unit_ref for point in request.points),
            collection_schema_digest=self.schema_digests[index],
            batch_request_digest=_digest(f"batch-{len(self.requests)}".encode()),
            point_write_digests=tuple(_digest(point.evidence_unit_ref.encode()) for point in request.points),
            reconciliation_used=False,
            repaired_missing_count=0,
        )


async def _wait_forever(_: float) -> None:
    """让独立心跳停在可取消等待，不消耗测试墙钟。"""

    await asyncio.Event().wait()


def _runner(
    *,
    claim: BuildAttemptClaimV1,
    pages: tuple[BuildInputPageV1, ...],
    clock: _Clock,
    completion: _Completion,
    authority: _Authority | None = None,
    builder: _EvidenceBuilder | None = None,
    content_reader: _ContentReader | None = None,
    content_store: _EvidenceContentStore | None = None,
    embedding: _Embedding | None = None,
    reuse_reader: BuildVectorReuseReaderPort | None = None,
    writer: _Writer | None = None,
    heartbeat_wait: Callable[[float], Awaitable[None]] = _wait_forever,
    authority_binding: KnowledgeBuildIdentityContextBindingV1 | None = None,
    storage_capacity: MutableStorageCapacityV1 | None = None,
) -> tuple[VectorIndexBuildAttemptRunnerV1, _Authority, _Embedding, _Writer]:
    """组合全部必需端口，不提供应用内空实现。"""

    active_authority = authority or _Authority(claim)
    active_embedding = embedding or _Embedding()
    active_writer = writer or _Writer()
    return (
        VectorIndexBuildAttemptRunnerV1(
            storage_capacity=storage_capacity or MutableStorageCapacityV1(),
            authority=active_authority,
            completion=completion,
            input_reader=_InputReader(pages, claim),
            content_reader=content_reader or _ContentReader(),
            evidence_builder=builder or _EvidenceBuilder(),
            evidence_content_store=content_store or _EvidenceContentStore(),
            embedding=active_embedding,
            reuse_reader=reuse_reader or _ReuseReader(),
            writer=active_writer,
            authority_binding=authority_binding or _authority_binding(claim),
            monotonic_ns=clock,
            heartbeat_wait=heartbeat_wait,
        ),
        active_authority,
        active_embedding,
        active_writer,
    )


def _request(claim: BuildAttemptClaimV1, *, deadline_ns: int = 1_000_000_000_000) -> BuildAttemptRunRequestV1:
    """形成只含控制面已创建身份和绝对截止的启动请求。"""

    return BuildAttemptRunRequestV1(
        space_ref=claim.identity.space_ref,
        attempt_ref=claim.identity.attempt_ref,
        worker_start_ref=claim.identity.worker_start_ref,
        deadline=AbsoluteBuildDeadlineV1(monotonic_deadline_ns=deadline_ns),
    )


@pytest.mark.parametrize("every,expected_recomputed", [(1, 0), (2, 8), (0, 16)])
def test_reuse_only_skips_embedding_and_preserves_full_current_write(
    every: int, expected_recomputed: int,
) -> None:
    """全命中、部分命中和全量计算共用完整证据提交、目标写入及撤权链路。"""
    claim = _claim()
    completion = _Completion()
    runner, _, embedding, writer = _runner(
        claim=claim, pages=_pages(claim, material_count=16), clock=_Clock(),
        completion=completion, reuse_reader=_ReuseReader(every),
    )
    result = asyncio.run(runner.run(_request(claim)))
    assert sum(len(batch.items) for batch in embedding.batches) == expected_recomputed
    assert len(writer.requests) == 1 and len(writer.requests[0].points) == 16
    assert len(completion.appended[0]) == 16
    summary = completion.reuse_summaries[0]
    assert summary.reused == 16 - expected_recomputed and summary.recomputed == expected_recomputed
    assert completion.success_claims == [result.claim]
    assert completion.failure_calls == []
    assert {point.evidence_unit_ref for point in writer.requests[0].points} == {
        row["evidence_unit_ref"] for row in completion.appended[0]
    }


def test_reuse_record_requires_complete_collection_before_space_binding() -> None:
    """持久化记录的集合格式错误和完整集合的空间不匹配须能分别诊断。"""
    space, attempt = _uuid7(1), _uuid7(2)
    fields = {"knowledge_version_ref": _uuid7(3), "attempt_ref": attempt}
    compact_space, compact_attempt = space.replace("-", ""), attempt.replace("-", "")
    with pytest.raises(ValueError, match="^build_reuse_collection_invalid$"):
        BuildReuseBaseV1.from_object({**fields, "collection_ref": f"kb_{compact_space[:-1]}_{compact_attempt}"})
    base = BuildReuseBaseV1.from_object({**fields, "collection_ref": f"kb_{compact_space}_{compact_attempt}"})
    base.require_space(space)
    with pytest.raises(ValueError, match="^build_reuse_space_mismatch$"):
        base.require_space(_uuid7(4))


def test_sealed_file_copies_verified_points_without_appending_its_evidence() -> None:
    """同一正式构建复制一个已封存文件并只为另一份新增材料分段、嵌入和追加目录。"""
    claim = _claim()
    pages = _pages(claim, material_count=2)
    retained, changed = pages[0].materials
    base = BuildReuseBaseV1(_uuid7(7901), _uuid7(7902),
                            f"kb_{claim.identity.space_ref.replace('-', '')}_{_uuid7(7902).replace('-', '')}")
    point = SealedFilePointV1(retained.material_ref, _uuid7(7903), _uuid7(7904), _digest(b"sealed"),
        _uuid7(7905), _digest(b"identity"), _digest(b"relations"), retained.content_object_ref,
        retained.canonical_size_bytes)
    receipt = _digest(b"copy")

    reader = _ReuseReader()
    reader.sealed = (point,)

    class Writer(_Writer):
        async def copy_sealed(self, batch: SealedFileCopyBatchV1) -> tuple[str, tuple[str, ...]]:
            assert batch.base == base and batch.points == (point,)
            return _SCHEMA_DIGEST, (receipt,)

    class Completion(_Completion):
        async def append_file_receipts(self, *, claim: BuildAttemptClaimV1, receipts: Mapping[str, str]) -> None:
            assert claim.identity.attempt_ref and receipts == {point.origin_point_ref: receipt[7:]}

    completion = Completion()
    content = _EvidenceContentStore()
    original = _canonical_content(uuid.UUID(retained.material_ref).int & 0xFFFF)
    assert _digest(original) == retained.content_object_ref
    content.objects[retained.content_object_ref] = original
    runner, _, embedding, writer = _runner(claim=claim, pages=pages, clock=_Clock(), completion=completion,
        content_store=content, reuse_reader=reader, writer=Writer(),
        authority_binding=replace(_authority_binding(claim), reuse_base=base))
    result = asyncio.run(runner.run(_request(claim)))
    assert result.evidence_unit_count == 2 and completion.success_claims == [result.claim]
    assert len(embedding.batches) == len(writer.requests) == len(completion.appended) == 1
    assert [row["material_ref"] for row in completion.appended[0]] == [changed.material_ref]


@pytest.mark.parametrize("mode,reason", [
    ("valid", "reused"), ("missing", "vector_missing"), ("dense_changed", "vector_invalid"),
    ("payload_changed", "vector_invalid"), ("unavailable", "read_unavailable"), ("base_deleted", "read_unavailable"),
    ("credential_revoked", "credential_rejected"),
    ("current_denied", None),
])
def test_reuse_reader_checks_actual_old_point_and_keeps_current_denial_fatal(
    monkeypatch: pytest.MonkeyPatch, mode: str, reason: str | None,
) -> None:
    """通过实际 HTTP 客户端核验旧点；坏点及旧集合故障重算，当前业务拒绝不能吞掉。"""
    original = _claim()
    now = datetime.now(UTC)
    claim = replace(original, identity=replace(original.identity, started_at=now,
                                              credential_expires_at=now + timedelta(hours=24)))
    base = BuildReuseBaseV1(_uuid7(8001), _uuid7(8002),
                           f"kb_{claim.identity.space_ref.replace('-', '')}_{_uuid7(8002).replace('-', '')}")
    binding = replace(_authority_binding(claim), reuse_base=base)
    page = _pages(claim, material_count=1)[0]
    material = page.materials[0]
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    requests: list[httpx2.Request] = []

    async def verify() -> tuple[BuildVectorReuseResultV1, ...]:
        units = tuple([unit async for unit in _EvidenceBuilder().iter_units(
            claim=claim, binding=page.binding, material=material, content=_ContentHandle(material),
        )])
        unit = units[0]
        item = _embedding_input(unit)
        point = replace(_vector_point(
            _PersistedEvidenceUnitV1(unit, _digest(unit.text.encode()), _digest(b"old-relations")),
            result=DocumentEmbeddingResultV1(item.evidence_unit_ref, item.dense_input_digest, _VECTOR),
            input_text=item.text, claim=claim,
        ), evidence_unit_ref=_uuid7(8003))
        digest = qdrant_point_write_digest_v1(point)
        observed: dict[str, object] = {
            "id": point.evidence_unit_ref,
            "payload": {
                "material_ref": point.material_ref, "source_ref": point.source_ref,
                "unit_identity_digest": point.unit_identity_digest,
                "dense_input_digest": point.dense_input_digest, "lexical_input_digest": point.lexical_input_digest,
                "required_relations_digest": point.required_relations_digest, "point_write_digest": digest,
            },
            "vector": {"dense": list(_VECTOR.values), "lexical_bm25": {"indices": [], "values": []}},
        }
        if mode == "dense_changed":
            observed["vector"] = {"dense": [0.0] * 1024, "lexical_bm25": {"indices": [], "values": []}}
        elif mode == "payload_changed":
            payload = observed["payload"]
            assert isinstance(payload, dict)
            payload["source_ref"] = _uuid7(8999)

        def respond(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            assert request.url.path == f"/collections/{base.collection_ref}/points"
            if mode == "unavailable":
                raise httpx2.ConnectError("fixture unavailable")
            status = 403 if mode == "credential_revoked" else 404 if mode == "base_deleted" else 200
            return httpx2.Response(status,
                                   json={"result": [] if mode == "missing" else [observed], "status": "ok"})

        client = FixedQdrantBuildClientV1(endpoints=endpoints, transport=httpx2.MockTransport(respond))
        reader = VerifiedBuildVectorReuseReaderV1(
            binding=binding, profile_digest=b"p" * 32, endpoints=endpoints, client=client,
            credential_loader=lambda identity: ValidatedQdrantWriterJwtV1(
                "fixture-token", identity.attempt_ref, identity.collection_ref, identity.writer_credential_ref,
                identity.credential_collection_ref, int(identity.credential_expires_at.timestamp()) - 30,
                base.collection_ref,
            ),
            monotonic_ns=lambda: 1,
        )

        async def candidates(
            selected: BuildAttemptClaimV1, inputs: list[dict[str, object]],
        ) -> list[Sequence[object]]:
            assert selected == claim and len(inputs) == 1
            if mode == "current_denied":
                raise PostgresStatementRejectedError("build_selected_source_changed")
            return [(uuid.UUID(item.evidence_unit_ref), "reused", uuid.UUID(point.evidence_unit_ref),
                     bytes.fromhex(digest[7:]))]

        monkeypatch.setattr(reader, "_read_candidates", candidates)
        try:
            return await reader.read_batch(claim=claim, units=units, inputs=(item,),
                                           deadline=AbsoluteBuildDeadlineV1(60_000_000_000))
        finally:
            await client.aclose()

    if reason is None:
        with pytest.raises(PostgresStatementRejectedError, match="build_selected_source_changed"):
            asyncio.run(verify())
        assert requests == []
    elif reason == "credential_rejected":
        with pytest.raises(VectorBuildIntegrityError, match="build_reuse_credential_rejected"):
            asyncio.run(verify())
    else:
        result = asyncio.run(verify())
        assert result[0].reason.value == reason and len(requests) == 1
        assert (result[0].vector == _VECTOR) if reason == "reused" else result[0].vector is None


def test_build_pages_256_and_batches_16_then_only_requests_success_revoke() -> None:
    """257 项跨两页并严格拆成十七个逻辑批，最终只进入 revoking。"""

    claim = _claim()
    clock = _Clock()
    completion = _Completion()
    pages = _pages(claim, material_count=257)
    content_store = _EvidenceContentStore()
    runner, authority, embedding, writer = _runner(
        claim=claim,
        pages=pages,
        clock=clock,
        completion=completion,
        content_store=content_store,
    )

    result = asyncio.run(runner.run(_request(claim)))

    assert authority.claim_calls == 1
    assert result.page_count == 2
    assert result.material_count == 257
    assert result.evidence_unit_count == 257
    assert result.vector_batch_count == 17
    assert [len(batch.items) for batch in embedding.batches] == [16] * 16 + [1]
    assert [len(request.points) for request in writer.requests] == [16] * 16 + [1]
    assert [len(batch) for batch in completion.appended] == [16] * 16 + [1]
    assert completion.success_claims == [result.claim]
    assert completion.failure_calls == []
    assert result.revoke_result.state == "revoking"
    first_material = pages[0].materials[0]
    first_request = content_store.requests[0]
    first_point = writer.requests[0].points[0]
    first_row = completion.appended[0][0]
    expected_relations_digest = _digest(
        b"knowledge_evidence_required_relations_v1"
        + pages[0].binding.build_input_digest
        + uuid.UUID(first_material.material_ref).bytes
    )
    assert first_request.content_object_ref == _digest(_evidence_text(1001, 1).encode())
    assert first_request.content_object_ref != first_material.content_object_ref
    assert first_point.required_relations_digest == expected_relations_digest
    assert first_row["required_relations_digest_hex"] == expected_relations_digest.removeprefix("sha256:")
    assert first_row["unit_ordinal"] == 0
    assert first_row["parent_stable_locator_ref"] == first_material.stable_locator_ref
    assert first_row["token_range"] == {"start_token": 0, "end_token_exclusive": 8}
    assert first_row["content_byte_range"] == {
        "start_byte": 0,
        "end_byte_exclusive": len(_evidence_text(1001, 1).encode()),
    }
    for request, evidence_rows in zip(writer.requests, completion.appended, strict=True):
        assert tuple(point.evidence_unit_ref for point in request.points) == tuple(
            str(row["evidence_unit_ref"]) for row in evidence_rows
        )
        assert tuple(point.unit_identity_digest.removeprefix("sha256:") for point in request.points) == tuple(
            str(row["unit_identity_digest_hex"]) for row in evidence_rows
        )


@pytest.mark.parametrize("late_stage", ["before_embedding", "embedding", "writer"])
def test_capacity_drop_after_external_work_blocks_next_write_but_requests_failure_revoke(late_stage: str) -> None:
    """TEI/Qdrant 返回后容量可能下降，后续普通写停止但失败撤权仍必须执行。"""

    claim = _claim()
    completion = _Completion()
    capacity = MutableStorageCapacityV1()
    if late_stage == "before_embedding":
        capacity.snapshot = StorageCapacitySnapshotV1(59 * 1_073_741_824, 3_000_000)

    async def lose_capacity() -> None:
        capacity.snapshot = StorageCapacitySnapshotV1(59 * 1_073_741_824, 3_000_000)

    runner, _, embedding, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        storage_capacity=capacity,
        embedding=_Embedding(after_call=lose_capacity if late_stage == "embedding" else None),
        writer=_Writer(after_call=lose_capacity if late_stage == "writer" else None),
    )
    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))
    assert isinstance(captured.value.__cause__, StorageCapacityUnavailable)
    assert len(embedding.batches) == (0 if late_stage == "before_embedding" else 1)
    assert len(writer.requests) == (1 if late_stage == "writer" else 0)
    assert completion.appended == []
    assert completion.success_claims == []
    assert len(completion.failure_calls) == 1


@pytest.mark.parametrize("late_stage", ["embedding", "writer"])
def test_late_external_result_is_discarded_without_post_deadline_database_call(
    late_stage: str,
) -> None:
    """外部调用返回时已过绝对截止，不得继续阶段或越过截止补数据库调用。"""

    claim = _claim()
    deadline_ns = 100_000_000_000
    clock = _Clock()
    completion = _Completion()

    async def expire() -> None:
        clock.value = deadline_ns

    embedding = _Embedding(after_call=expire if late_stage == "embedding" else None)
    writer = _Writer(after_call=expire if late_stage == "writer" else None)
    runner, _, _, _ = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=clock,
        completion=completion,
        embedding=embedding,
        writer=writer,
    )

    with pytest.raises(VectorIndexBuildRevokeRequestFailed) as captured:
        asyncio.run(runner.run(_request(claim, deadline_ns=deadline_ns)))

    assert captured.value.failure_code == "vector_build_unavailable"
    assert completion.failure_calls == []
    assert completion.success_claims == []
    assert completion.appended == []
    assert len(writer.requests) == (1 if late_stage == "writer" else 0)


@pytest.mark.parametrize("mismatch_kind", ["binding", "parent_locator"])
def test_draft_binding_mismatch_fails_before_content_or_vector_side_effects(
    mismatch_kind: str,
) -> None:
    """旧资料快照或非当前材料父定位不能进入正文存储和向量服务。"""

    claim = _claim()
    completion = _Completion()
    content_store = _EvidenceContentStore()
    runner, _, embedding, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(
            mismatch_binding=mismatch_kind == "binding",
            mismatch_parent_locator=mismatch_kind == "parent_locator",
        ),
        content_store=content_store,
    )

    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))

    assert captured.value.failure_code == "vector_build_integrity_failed"
    assert embedding.batches == []
    assert writer.requests == []
    assert content_store.requests == []
    assert completion.appended == []
    assert completion.failure_calls[0][1] == "vector_build_integrity_failed"


@pytest.mark.parametrize("corrupt_boundary", ["canonical_content", "evidence_readback"])
def test_streamed_content_digest_mismatch_fails_before_vector_side_effects(
    corrupt_boundary: str,
) -> None:
    """规范正文或 CAS 独立回读的任一完整字节漂移都在向量调用前失败。"""

    claim = _claim()
    completion = _Completion()
    content_store = _EvidenceContentStore(corrupt_readback=corrupt_boundary == "evidence_readback")
    runner, _, embedding, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        content_reader=_ContentReader(corrupt_bytes=corrupt_boundary == "canonical_content"),
        content_store=content_store,
    )

    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))

    assert captured.value.failure_code == "vector_build_integrity_failed"
    assert embedding.batches == []
    assert writer.requests == []
    assert completion.appended == []
    assert len(content_store.requests) == (1 if corrupt_boundary == "evidence_readback" else 0)


def test_identical_evidence_text_uses_one_verified_cas_object_without_cross_attempt_identity_reuse() -> None:
    """相同正文按摘要安全去重，但每个材料的证据身份和追加行仍保持独立。"""

    claim = _claim()
    completion = _Completion()
    content_store = _EvidenceContentStore()
    runner, _, _, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=2, duplicate_text=True),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(duplicate_text=True),
        content_reader=_ContentReader(duplicate_text=True),
        content_store=content_store,
    )

    result = asyncio.run(runner.run(_request(claim)))

    assert result.evidence_unit_count == 2
    assert len(content_store.requests) == 2
    assert len(content_store.objects) == 1
    assert len({request.content_object_ref for request in content_store.requests}) == 1
    assert len({point.unit_identity_digest for point in writer.requests[0].points}) == 2
    assert len({str(row["content_object_ref"]) for row in completion.appended[0]}) == 1


def test_evidence_text_must_equal_the_registered_parent_byte_range() -> None:
    """分段实现返回的正文若不等于父正文范围，任何持久化或向量调用都不得发生。"""

    claim = _claim()
    completion = _Completion()
    content_store = _EvidenceContentStore()
    runner, _, embedding, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(duplicate_text=True),
        content_store=content_store,
    )

    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))

    assert captured.value.failure_code == "vector_build_integrity_failed"
    assert content_store.requests == []
    assert embedding.batches == []
    assert writer.requests == []
    assert completion.appended == []


def test_heartbeat_stale_after_external_result_skips_heartbeat_and_requests_cleanup() -> None:
    """外部等待跨过 300 秒时不调用会被适配器预拒绝的心跳，而直接清理。"""

    claim = _claim()
    clock = _Clock()
    completion = _Completion()

    async def make_heartbeat_stale() -> None:
        clock.value = claim.heartbeat_boottime_ns + 300_000_000_000

    embedding = _Embedding(after_call=make_heartbeat_stale)
    runner, authority, _, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=clock,
        completion=completion,
        embedding=embedding,
    )

    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))

    assert captured.value.failure_code == "vector_build_unavailable"
    assert authority.heartbeats == []
    assert writer.requests == []
    assert completion.failure_calls[0][1] == "vector_build_unavailable"


@pytest.mark.parametrize(
    ("blocked_phase", "expected_error"),
    [
        ("claim", VectorIndexBuildAttemptStateUnknown),
        ("publication", VectorIndexBuildAttemptStateUnknown),
        ("append", VectorIndexBuildAttemptStateUnknown),
        ("success_revoke", VectorIndexBuildAttemptStateUnknown),
        ("failure_revoke", VectorIndexBuildRevokeRequestFailed),
    ],
)
def test_critical_postgres_calls_share_one_absolute_deadline(
    blocked_phase: str,
    expected_error: type[BaseException],
) -> None:
    """claim、发布登记、append 与两类 revoke 都不能越过启动请求的同一绝对截止。"""

    clock = _RealtimeClock()
    claim = _claim(heartbeat=clock())
    authority = _Authority(claim, block_claim=blocked_phase == "claim")
    completion = _Completion(blocked_phase=None if blocked_phase == "claim" else blocked_phase)
    runner, _, _, _ = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=clock,
        completion=completion,
        authority=authority,
        builder=_EvidenceBuilder(mismatch_binding=blocked_phase == "failure_revoke"),
    )
    deadline_ns = clock() + 250_000_000
    started = time.monotonic()

    with pytest.raises(expected_error):
        asyncio.run(runner.run(_request(claim, deadline_ns=deadline_ns)))

    assert time.monotonic() - started < 1.0
    assert completion.success_claims == []
    assert completion.failure_calls == []


def test_confirmed_database_rejection_requests_failure_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库明确拒绝后清除在途标志，沿原路径撤权，不能滞留为状态未知。"""

    claim = _claim()
    completion = _Completion()

    async def reject(**_kwargs: object) -> None:
        raise BuildAttemptWriteRejected("vector_build_database_rejected")

    monkeypatch.setattr(completion, "request_success_revoke", reject)
    runner, _, _, _ = _runner(claim=claim, pages=_pages(claim, material_count=1), clock=_Clock(), completion=completion)
    with pytest.raises(VectorIndexBuildAttemptFailed) as raised:
        asyncio.run(runner.run(_request(claim)))
    assert raised.value.failure_code == "vector_build_database_rejected"
    assert completion.failure_calls[0][1] == "vector_build_database_rejected"


def test_catalog_append_can_finish_across_heartbeat_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """下一次可续租并非当前授权到期；一次正常提交跨过该时点后由原工作器续持。"""
    claim = _claim()
    clock = _Clock()
    completion = _Completion()
    append = completion.append_evidence_batch

    async def approach_heartbeat() -> None:
        clock.value = claim.heartbeat_boottime_ns + 30_000_000_000 - 1

    async def commit(**kwargs: Any) -> BuildAttemptPhaseResultV1:
        await asyncio.sleep(0.001)
        clock.value += 1_000_000
        return await append(**kwargs)

    monkeypatch.setattr(completion, "append_evidence_batch", commit)
    runner, authority, _, _ = _runner(
        claim=claim, pages=_pages(claim, material_count=1), clock=clock,
        completion=completion, writer=_Writer(after_call=approach_heartbeat),
    )
    asyncio.run(runner.run(_request(claim)))
    assert len(completion.appended) == len(authority.heartbeats) == len(completion.success_claims) == 1
    assert completion.success_claims[0].heartbeat_boottime_ns == clock.value


def test_stalled_append_respects_per_write_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """真正悬挂的事务仍在单次写预算内停止，不能等待到 300 秒失联或假定写入失败。"""

    monkeypatch.setattr(vector_index_attempt, "_DATABASE_WRITE_MAX_SECONDS", 0.05)
    claim = _claim()
    clock = _Clock()
    completion = _Completion(blocked_phase="append")

    async def approach_next_heartbeat() -> None:
        clock.value = claim.heartbeat_boottime_ns + 29_950_000_000

    writer = _Writer(after_call=approach_next_heartbeat)
    runner, authority, _, _ = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=clock,
        completion=completion,
        writer=writer,
    )
    started = time.monotonic()

    with pytest.raises(VectorIndexBuildAttemptStateUnknown):
        asyncio.run(runner.run(_request(claim)))

    assert time.monotonic() - started < 0.5
    assert authority.heartbeats == []
    assert completion.failure_calls == []
    assert completion.success_claims == []


def test_schema_change_after_first_batch_revokes_without_appending_changed_batch() -> None:
    """同一尝试的集合模式在批间变化时，只保留首批证据并清理整个尝试。"""

    claim = _claim()
    completion = _Completion()
    writer = _Writer(schema_digests=(_SCHEMA_DIGEST, "sha256:" + "92" * 32))
    runner, _, _, _ = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(units_per_material=17),
        writer=writer,
    )

    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))

    assert captured.value.failure_code == "vector_build_integrity_failed"
    assert len(writer.requests) == 2
    assert [len(batch) for batch in completion.appended] == [16]
    assert completion.success_claims == []
    assert completion.failure_calls[0][1] == "vector_build_integrity_failed"


def test_same_batch_parent_cycle_is_rejected_before_external_side_effects() -> None:
    """同批父图的两节点环在向量生成和索引写入前失败关闭。"""

    claim = _claim()
    completion = _Completion()
    runner, _, embedding, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(
            units_per_material=2,
            parent_by_ordinal={1: 2, 2: 1},
        ),
    )

    with pytest.raises(VectorIndexBuildAttemptFailed) as captured:
        asyncio.run(runner.run(_request(claim)))

    assert captured.value.failure_code == "vector_build_integrity_failed"
    assert embedding.batches == []
    assert writer.requests == []
    assert completion.appended == []
    assert completion.failure_calls[0][1] == "vector_build_integrity_failed"


def test_cross_batch_parent_must_resolve_to_previously_committed_same_material() -> None:
    """第二批可引用首批父节点；数据库外键共同证明跨批边只能向后指。"""

    claim = _claim()
    completion = _Completion()
    runner, _, _, _ = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(
            units_per_material=17,
            parent_by_ordinal={17: 1},
        ),
    )

    result = asyncio.run(runner.run(_request(claim)))

    assert result.evidence_unit_count == 17
    assert [len(batch) for batch in completion.appended] == [16, 1]
    first_ref = str(completion.appended[0][0]["evidence_unit_ref"])
    assert completion.appended[1][0]["parent_unit_ref"] == first_ref


def test_cross_batch_future_parent_is_rejected_by_authoritative_append() -> None:
    """首批不得引用未来批节点；数据库结果不明时不继续构造回边或盲补撤销。"""

    claim = _claim()
    completion = _Completion()
    runner, _, _, writer = _runner(
        claim=claim,
        pages=_pages(claim, material_count=1),
        clock=_Clock(),
        completion=completion,
        builder=_EvidenceBuilder(
            units_per_material=17,
            parent_by_ordinal={1: 17, 17: 1},
        ),
    )

    with pytest.raises(VectorIndexBuildAttemptStateUnknown):
        asyncio.run(runner.run(_request(claim)))

    assert len(writer.requests) == 1
    assert completion.appended == []
    assert completion.failure_calls == []
    assert completion.success_claims == []


def test_independent_heartbeat_renews_claim_while_embedding_is_waiting() -> None:
    """串行外部调用未返回时，独立心跳仍更新 claim 并供后续追加和撤销使用。"""

    async def scenario() -> None:
        claim = _claim()
        clock = _Clock()
        completion = _Completion()
        authority = _Authority(claim)

        async def wait_for_heartbeat() -> None:
            await authority.heartbeat_seen.wait()

        embedding = _Embedding(after_call=wait_for_heartbeat)
        first_wait = True

        async def heartbeat_wait(_: float) -> None:
            nonlocal first_wait
            if first_wait:
                first_wait = False
                await embedding.started.wait()
                clock.value += 30_000_000_000
                return
            await asyncio.Event().wait()

        runner, _, _, _ = _runner(
            claim=claim,
            pages=_pages(claim, material_count=1),
            clock=clock,
            completion=completion,
            authority=authority,
            embedding=embedding,
            heartbeat_wait=heartbeat_wait,
        )
        result = await runner.run(_request(claim))

        assert authority.heartbeats == [31_000_000_000]
        assert result.claim.heartbeat_boottime_ns == 31_000_000_000
        assert completion.success_claims[0].heartbeat_boottime_ns == 31_000_000_000
        assert all(phase_claim.heartbeat_boottime_ns == 31_000_000_000 for phase_claim, _ in completion.failure_calls)

    asyncio.run(scenario())


def test_heartbeat_database_result_unknown_does_not_compete_with_control_revoke() -> None:
    """权威心跳结果未知时停止工作器，不能再用应用失败原因覆盖取消或孤儿撤销。"""

    async def scenario() -> None:
        claim = _claim()
        clock = _Clock()
        completion = _Completion()
        authority = _Authority(claim)
        authority.heartbeat_error = RuntimeError("database result unknown")
        release_embedding = asyncio.Event()

        async def block_embedding() -> None:
            await release_embedding.wait()

        embedding = _Embedding(after_call=block_embedding)
        first_wait = True

        async def heartbeat_wait(_: float) -> None:
            nonlocal first_wait
            if first_wait:
                first_wait = False
                await embedding.started.wait()
                clock.value += 30_000_000_000
                return
            await asyncio.Event().wait()

        runner, _, _, _ = _runner(
            claim=claim,
            pages=_pages(claim, material_count=1),
            clock=clock,
            completion=completion,
            authority=authority,
            embedding=embedding,
            heartbeat_wait=heartbeat_wait,
        )

        with pytest.raises(VectorIndexBuildAttemptStateUnknown):
            await runner.run(_request(claim))
        assert completion.failure_calls == []
        assert completion.success_claims == []
        assert completion.appended == []

    asyncio.run(scenario())


def test_task_cancellation_requests_failure_revoke_after_stopping_heartbeat() -> None:
    """本地任务取消不是成功，也不能遗漏本尝试的失败清理请求。"""

    async def scenario() -> None:
        claim = _claim()
        completion = _Completion()
        release_embedding = asyncio.Event()

        async def block_embedding() -> None:
            await release_embedding.wait()

        embedding = _Embedding(after_call=block_embedding)
        runner, _, _, _ = _runner(
            claim=claim,
            pages=_pages(claim, material_count=1),
            clock=_Clock(),
            completion=completion,
            embedding=embedding,
        )
        task = asyncio.create_task(runner.run(_request(claim)))
        await embedding.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert completion.failure_calls[0][1] == "vector_build_canceled"
        assert completion.success_claims == []
        assert completion.appended == []

    asyncio.run(scenario())


@pytest.mark.parametrize("failed_creation", (1, 2))
@pytest.mark.parametrize("cancelled", (False, True))
def test_task_creation_failure_stops_owned_work_before_failure_revoke(
    monkeypatch: pytest.MonkeyPatch, failed_creation: int, cancelled: bool,
) -> None:
    """构建或心跳未能创建时关闭未交付协程，并在撤权前停止已经创建的任务。"""
    async def scenario() -> None:
        claim = _claim()
        completion = _Completion()
        runner, _, _, writer = _runner(
            claim=claim, pages=_pages(claim, material_count=1), clock=_Clock(), completion=completion,
        )
        failure = asyncio.CancelledError() if cancelled else RuntimeError("task creation rejected")
        operations: list[Coroutine[Any, Any, object]] = []
        tasks: list[asyncio.Task[object]] = []
        create_task = asyncio.create_task

        def create(operation: Coroutine[Any, Any, object]) -> asyncio.Task[object]:
            operations.append(operation)
            if len(operations) == failed_creation:
                raise failure
            task = create_task(operation)
            tasks.append(task)
            return task

        try:
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "create_task", create)
                expected = asyncio.CancelledError if cancelled else VectorIndexBuildAttemptFailed
                with pytest.raises(expected) as captured:
                    await runner.run(_request(claim))
            assert (captured.value if cancelled else captured.value.__cause__) is failure
            assert all(task.done() for task in tasks)
            assert all(inspect.getcoroutinestate(operation) == inspect.CORO_CLOSED for operation in operations)
            assert len(completion.failure_calls) == 1
            assert not completion.success_claims and not completion.appended and not writer.requests
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for operation in operations:
                operation.close()

    asyncio.run(scenario())
