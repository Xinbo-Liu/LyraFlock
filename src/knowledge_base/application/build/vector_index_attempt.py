"""把数据库固定的材料逐批构建为一次隔离向量索引尝试。"""

from __future__ import annotations

import asyncio
import struct
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TypeVar

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.primitives import require_uuidv7_v1 as _require_uuidv7
from agent_contracts.observability.phases import observe_runtime_phase_v1
from knowledge_base.domain.analysis.table_rows import (
    table_retrieval_text_v1,
)
from knowledge_base.domain.build.build_attempts import (
    BuildAttemptClaimV1,
    BuildAttemptPhaseResultV1,
)
from knowledge_base.domain.build.build_broker import KnowledgeBuildIdentityContextBindingV1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceContentCreateRequestV1,
    BuildEvidenceUnitDraftV1,
    BuildNonRetrievableSegmentV1,
    EvidenceContentWriteResultV1,
    require_build_degradation_transport_v1,
)
from knowledge_base.domain.build.build_input import (
    CANONICAL_MATERIAL_MAXIMUM_BYTES_V1,
    BuildInputBindingV1,
    BuildInputMaterialV1,
)
from knowledge_base.domain.build.build_reuse import (
    BuildReuseReasonV1,
    BuildReuseSummaryV1,
    SealedFileCopyBatchV1,
    SealedFilePointV1,
)
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1, normalize_cas_publication_objects_v1
from knowledge_base.domain.build.vector_build import (
    MAXIMUM_VECTOR_BATCH_ITEMS_V1,
    AbsoluteBuildDeadlineV1,
    BuildVectorPointV1,
    DocumentEmbeddingBatchV1,
    DocumentEmbeddingInputV1,
    DocumentEmbeddingResultV1,
    VectorBatchWriteResultV1,
    VectorBuildIntegrityError,
    VectorBuildResultUnknown,
    VectorBuildUnavailable,
    VectorWriteBatchRequestV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityUnavailable
from knowledge_base.domain.foundation.canonical import require_sha256_v1
from knowledge_base.ports.build_attempts import (
    BuildAttemptAuthorityPort,
    BuildAttemptCompletionPort,
    BuildAttemptWriteRejected,
)
from knowledge_base.ports.build_input import BuildInputReaderPort
from knowledge_base.ports.build_materials import (
    BuildMaterialContentHandlePort,
    BuildMaterialContentReaderPort,
    DeterministicEvidenceUnitBuilderPort,
    EvidenceContentCasPort,
    EvidenceContentReadbackHandlePort,
)
from knowledge_base.ports.build_reuse import BuildVectorReuseReaderPort
from knowledge_base.ports.storage_capacity import StorageCapacityObservationPort
from knowledge_base.ports.vector_build import (
    DocumentEmbeddingPort,
    VectorIndexBuildWriterPort,
)

__all__ = [
    "BuildAttemptRunRequestV1",
    "VectorIndexBuildAttemptFailed",
    "VectorIndexBuildAttemptRevokeRequestedV1",
    "VectorIndexBuildAttemptRunnerV1",
    "VectorIndexBuildAttemptStateUnknown",
    "VectorIndexBuildRevokeRequestFailed",
]

_HEARTBEAT_INTERVAL_NS = 30_000_000_000
_HEARTBEAT_STALE_AFTER_NS = 300_000_000_000
_DATABASE_WRITE_MAX_SECONDS = 30.0
_EVIDENCE_CONTENT_CHUNK_BYTES = 65_536
_REQUIRED_RELATIONS_DIGEST_DOMAIN = b"knowledge_evidence_required_relations_v1"
_DatabaseResultT = TypeVar("_DatabaseResultT")


@dataclass(frozen=True, slots=True)
class BuildAttemptRunRequestV1:
    """启动一次已经由控制面创建的隔离索引构建任务。"""

    space_ref: str
    attempt_ref: str
    worker_start_ref: str
    deadline: AbsoluteBuildDeadlineV1

    def __post_init__(self) -> None:
        """在领取写凭据之前拒绝非法任务身份或缺失截止。"""

        for field_name in ("space_ref", "attempt_ref", "worker_start_ref"):
            _require_uuidv7(getattr(self, field_name), field_name=field_name)
        if not isinstance(self.deadline, AbsoluteBuildDeadlineV1):
            raise KnowledgeContractError("索引构建请求缺少绝对截止")


@dataclass(frozen=True, slots=True)
class VectorIndexBuildAttemptRevokeRequestedV1:
    """全部批次完成且写凭据撤销已经进入数据库待办的结果。"""

    claim: BuildAttemptClaimV1
    binding: BuildInputBindingV1
    revoke_result: BuildAttemptPhaseResultV1
    page_count: int
    material_count: int
    evidence_unit_count: int
    vector_batch_count: int
    collection_schema_digest: str

    def __post_init__(self) -> None:
        """此应用服务只允许返回 revoking，不能越权声称 succeeded。"""

        if self.revoke_result.state != "revoking":
            raise KnowledgeContractError("索引构建应用结果必须停留在 revoking")
        for field_name in ("page_count", "material_count", "evidence_unit_count", "vector_batch_count"):
            value = getattr(self, field_name)
            if type(value) is not int or value <= 0:
                raise KnowledgeContractError(f"{field_name} 必须为正整数")
        require_sha256_v1(self.collection_schema_digest, field_name="collection_schema_digest")


class VectorIndexBuildAttemptFailed(RuntimeError):
    """构建失败且失败撤销已经由数据库接收。"""

    def __init__(self, failure_code: str, revoke_result: BuildAttemptPhaseResultV1) -> None:
        """保留稳定失败码和 revoking 结果，不泄露上游异常文本。

        参数:
            failure_code（str）表示数据库允许持久化的固定构建失败分类。
            revoke_result（BuildAttemptPhaseResultV1）表示失败清理已经进入 revoking 的权威阶段结果。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code
        self.revoke_result = revoke_result


class VectorIndexBuildRevokeRequestFailed(RuntimeError):
    """构建已经失败，但数据库未能确认失败撤销请求。"""

    def __init__(self, failure_code: str) -> None:
        """只暴露原构建失败分类，调用方必须停止本工作器。

        参数:
            failure_code（str）表示触发失败撤权请求的原始固定失败分类。
        """

        super().__init__("vector_build_revoke_request_failed")
        self.failure_code = failure_code


class VectorIndexBuildAttemptStateUnknown(RuntimeError):
    """数据库写操作返回前中断，任务可能已经自行进入撤销。"""

    def __init__(self) -> None:
        """要求调用方停止工作器，不能用另一撤销原因覆盖数据库事实。"""

        super().__init__("vector_build_database_state_unknown")


class _BuildExecutionRejected(RuntimeError):
    """应用层发现可稳定分类的构建不变量破坏。"""

    def __init__(self, failure_code: str) -> None:
        super().__init__(failure_code)
        self.failure_code = failure_code


class _BuildDatabaseStateUnknown(RuntimeError):
    """领取续持或阶段提交可能已在数据库完成，禁止盲目补偿。"""


@dataclass(slots=True)
class _ClaimState:
    """在异常路径仍保留最后一次数据库确认的心跳身份。"""

    claim: BuildAttemptClaimV1
    database_write_in_flight: bool = False
    database_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    heartbeat_stop: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(slots=True)
class _BuildCounters:
    """只记录本进程已由数据库确认的构建批次数量。"""

    pages: int = 0
    materials: int = 0
    evidence_units: int = 0
    vector_batches: int = 0


@dataclass(frozen=True, slots=True)
class _PersistedEvidenceUnitV1:
    """证据草稿与应用权威派生、写后回读核对的存储身份。"""

    draft: BuildEvidenceUnitDraftV1
    content_object_ref: str
    required_relations_digest: str


class VectorIndexBuildAttemptRunnerV1:
    """串行执行固定分页、材料分段、向量生成、写入和目录证据追加。

    本服务不创建集合、凭据或构建任务，也不采用最终成功或失败结果。无论正常
    完成还是任一批次失败，最后动作都只能是数据库控制的写凭据撤销请求。
    """

    def __init__(
        self,
        *,
        authority: BuildAttemptAuthorityPort,
        completion: BuildAttemptCompletionPort,
        input_reader: BuildInputReaderPort,
        content_reader: BuildMaterialContentReaderPort,
        evidence_builder: DeterministicEvidenceUnitBuilderPort,
        evidence_content_store: EvidenceContentCasPort,
        embedding: DocumentEmbeddingPort,
        reuse_reader: BuildVectorReuseReaderPort,
        writer: VectorIndexBuildWriterPort,
        storage_capacity: StorageCapacityObservationPort,
        authority_binding: KnowledgeBuildIdentityContextBindingV1,
        monotonic_ns: Callable[[], int],
        heartbeat_wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """要求显式注入全部真实边界；不存在空实现或 ``None`` 回退。

        参数:
            authority（BuildAttemptAuthorityPort）表示领取并续持数据库构建租约的端口。
            completion（BuildAttemptCompletionPort）表示追加证据批次并请求成功或失败撤权的端口。
            input_reader（BuildInputReaderPort）表示按数据库分页读取冻结构建输入的端口。
            content_reader（BuildMaterialContentReaderPort）表示打开规范材料稳定正文句柄的端口。
            evidence_builder（DeterministicEvidenceUnitBuilderPort）表示按固定规则产生证据单元的端口。
            evidence_content_store（EvidenceContentCasPort）表示写入并回读证据正文 CAS 的端口。
            embedding（DocumentEmbeddingPort）表示生成锁定维度稠密向量的中立模型端口。
            reuse_reader（BuildVectorReuseReaderPort）表示只读取本次固定基准并核验旧稠密向量的端口。
            writer（VectorIndexBuildWriterPort）表示把核验后的向量批写入本尝试独立集合的端口。
            storage_capacity（StorageCapacityObservationPort）表示即时观测实际持久数据文件系统的端口。
            authority_binding（KnowledgeBuildIdentityContextBindingV1）表示宿主 broker 从数据库取得的密封权限绑定。
            monotonic_ns（Callable[[], int]）表示读取租约和绝对截止所用单调时钟的函数。
            heartbeat_wait（Callable[[float], Awaitable[None]]）表示等待下一次独立租约续持的异步函数。
        """

        dependencies = (
            authority,
            completion,
            input_reader,
            content_reader,
            evidence_builder,
            evidence_content_store,
            embedding,
            reuse_reader,
            writer,
            storage_capacity,
            authority_binding,
            monotonic_ns,
            heartbeat_wait,
        )
        if any(dependency is None for dependency in dependencies):
            raise TypeError("vector_index_build_dependency_missing")
        if not callable(monotonic_ns) or not callable(heartbeat_wait):
            raise TypeError("vector_index_build_clock_dependency_invalid")
        if not isinstance(authority_binding, KnowledgeBuildIdentityContextBindingV1):
            raise TypeError("vector_index_build_authority_binding_invalid")
        self._authority = authority
        self._completion = completion
        self._input_reader = input_reader
        self._content_reader = content_reader
        self._evidence_builder = evidence_builder
        self._evidence_content_store = evidence_content_store
        self._embedding = embedding
        self._reuse_reader = reuse_reader
        self._writer = writer
        self._storage_capacity = storage_capacity
        self._authority_binding = authority_binding
        self._monotonic_ns = monotonic_ns
        self._heartbeat_wait = heartbeat_wait

    async def run(
        self,
        request: BuildAttemptRunRequestV1,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        """运行当前尝试，成功只请求撤销写权限，失败只请求清理全部派生物。

        参数:
            request（BuildAttemptRunRequestV1）表示已由控制面创建且带绝对截止的构建尝试。

        返回:
            VectorIndexBuildAttemptRevokeRequestedV1: 所有材料完成且成功撤权已进入数据库待办的结果。
        """

        if not isinstance(request, BuildAttemptRunRequestV1):
            raise TypeError("vector_index_build_request_invalid")
        initial_boottime_ns = self._read_monotonic_ns()
        request.deadline.remaining_seconds(monotonic_now_ns=initial_boottime_ns)
        if initial_boottime_ns <= 0:
            raise VectorBuildUnavailable("vector_build_boottime_unavailable")
        try:
            claim = await self._await_database_call(
                deadline=request.deadline,
                state=None,
                result_unknown_code="vector_build_claim_result_unknown",
                call=lambda: self._authority.claim(
                    space_ref=request.space_ref,
                    attempt_ref=request.attempt_ref,
                    worker_start_ref=request.worker_start_ref,
                    heartbeat_boottime_ns=initial_boottime_ns,
                ),
            )
            _require_claim_matches_request(
                claim,
                request=request,
                authority_binding=self._authority_binding,
            )
        except asyncio.CancelledError as error:
            raise VectorIndexBuildAttemptStateUnknown() from error
        except Exception as error:
            raise VectorIndexBuildAttemptStateUnknown() from error
        state = _ClaimState(claim=claim)
        try:
            return await self._run_with_heartbeat(request=request, state=state)
        except asyncio.CancelledError as error:
            if state.database_write_in_flight:
                raise VectorIndexBuildAttemptStateUnknown() from error
            try:
                await self._request_failure_revoke(
                    state=state,
                    deadline=request.deadline,
                    failure_code="vector_build_canceled",
                )
            except asyncio.CancelledError as revoke_error:
                raise VectorIndexBuildAttemptStateUnknown() from revoke_error
            except Exception as revoke_error:
                raise VectorIndexBuildRevokeRequestFailed("vector_build_canceled") from revoke_error
            raise error
        except _BuildDatabaseStateUnknown as error:
            raise VectorIndexBuildAttemptStateUnknown() from error
        except Exception as error:
            if state.database_write_in_flight:
                raise VectorIndexBuildAttemptStateUnknown() from error
            failure_code = _failure_code(error)
            try:
                revoke_result = await self._request_failure_revoke(
                    state=state,
                    deadline=request.deadline,
                    failure_code=failure_code,
                )
            except asyncio.CancelledError as revoke_error:
                raise VectorIndexBuildAttemptStateUnknown() from revoke_error
            except Exception as revoke_error:
                raise VectorIndexBuildRevokeRequestFailed(failure_code) from revoke_error
            raise VectorIndexBuildAttemptFailed(failure_code, revoke_result) from error

    async def _run_with_heartbeat(
        self,
        *,
        request: BuildAttemptRunRequestV1,
        state: _ClaimState,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        """并行维持数据库心跳；创建失败或任一任务退出时，先收回本次全部协作任务。"""

        operations = (
            self._run_claimed(request=request, state=state),
            self._heartbeat_loop(state=state, deadline=request.deadline),
        )
        tasks: list[asyncio.Task[VectorIndexBuildAttemptRevokeRequestedV1]] = []
        try:
            for operation in operations:
                tasks.append(asyncio.create_task(operation))
            build_task, heartbeat_task = tasks
            done, _ = await asyncio.wait(
                {build_task, heartbeat_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            return await (build_task if build_task in done else heartbeat_task)
        finally:
            for operation in operations[len(tasks):]:
                operation.close()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _heartbeat_loop(
        self,
        *,
        state: _ClaimState,
        deadline: AbsoluteBuildDeadlineV1,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        """到可续租时串行取得数据库锁，不能与原工作器尚未确认的事务争用身份。"""

        while True:
            await self._heartbeat_wait(_HEARTBEAT_INTERVAL_NS / 1_000_000_000)
            if state.heartbeat_stop.is_set():
                await asyncio.Event().wait()
            await self._checkpoint(
                state=state,
                deadline=deadline,
                skip_if_heartbeat_stopped=True,
            )

    async def _run_claimed(
        self,
        *,
        request: BuildAttemptRunRequestV1,
        state: _ClaimState,
    ) -> VectorIndexBuildAttemptRevokeRequestedV1:
        """在已领取身份下完成所有页，任何异常交由唯一失败撤销路径处理。"""

        counters = _BuildCounters()
        locked_binding: BuildInputBindingV1 | None = None
        after_material_ref: str | None = None
        seen_page_cursors: set[str] = set()
        pending_units: list[BuildEvidenceUnitDraftV1] = []
        collection_schema_digest: str | None = None
        previous_material_ref_bytes: bytes | None = None
        non_retrievable: list[BuildNonRetrievableSegmentV1] = []
        base = self._authority_binding.reuse_base
        sealed = self._reuse_reader.sealed_points(state.claim) if base is not None else None
        point = await anext(sealed, None) if sealed is not None else None
        pending_copies: list[SealedFilePointV1] = []

        receipts: dict[str, str] = {}

        async def commit_receipts() -> None:
            async with state.database_lock:
                await self._await_database_call(
                    deadline=request.deadline, state=state,
                    result_unknown_code="vector_build_file_receipts_result_unknown",
                    call=lambda: self._completion.append_file_receipts(claim=state.claim, receipts=receipts),
                )
                state.database_write_in_flight = False
            receipts.clear()

        async def copy_batch() -> None:
            nonlocal collection_schema_digest
            if base is None:
                raise _BuildExecutionRejected("build_reuse_current_binding_invalid")
            self._storage_capacity.observe_capacity().require_persistent_write()
            digest, writes = await self._writer.copy_sealed(
                SealedFileCopyBatchV1(state.claim.identity, request.deadline, base, tuple(pending_copies)),
            )
            if collection_schema_digest is not None and digest != collection_schema_digest:
                raise _BuildExecutionRejected("vector_build_collection_schema_changed")
            collection_schema_digest = digest
            for entry, write_digest in zip(pending_copies, writes, strict=True):
                require_sha256_v1(write_digest, field_name="point_write_digest")
                receipts[entry.origin_point_ref] = write_digest[7:]
            if len(receipts) >= 256:
                await commit_receipts()
            counters.evidence_units += len(pending_copies)
            counters.vector_batches += 1
            pending_copies.clear()

        while True:
            await self._checkpoint(state=state, deadline=request.deadline)
            page = await self._input_reader.read_page(
                operation_ref=state.claim.created_operation_ref,
                attempt_ref=state.claim.identity.attempt_ref,
                worker_start_ref=state.claim.identity.worker_start_ref,
                after_material_ref=after_material_ref,
            )
            await self._checkpoint(state=state, deadline=request.deadline)
            if page is None:
                if locked_binding is None:
                    raise _BuildExecutionRejected("vector_build_input_empty")
                break
            if page.binding.knowledge_version_ref != state.claim.knowledge_version_ref:
                raise _BuildExecutionRejected("vector_build_input_version_mismatch")
            _require_build_input_binding_authority(
                page.binding,
                authority_binding=self._authority_binding,
            )
            if locked_binding is None:
                locked_binding = page.binding
            elif page.binding != locked_binding:
                raise _BuildExecutionRejected("vector_build_input_binding_changed")
            counters.pages += 1

            for material in page.materials:
                material_ref_bytes = uuid.UUID(material.material_ref).bytes
                if previous_material_ref_bytes is not None and material_ref_bytes <= previous_material_ref_bytes:
                    raise _BuildExecutionRejected("vector_build_material_order_changed")
                previous_material_ref_bytes = material_ref_bytes
                counters.materials += 1
                if point is not None and point.material_ref < material.material_ref:
                    raise _BuildExecutionRejected("build_reuse_current_input_invalid")
                if point is not None and point.material_ref == material.material_ref and sealed is not None:
                    await self._evidence_content_store.stage_sealed_content(
                        attempt_ref=request.attempt_ref, content_digest=material.content_object_ref,
                        size_bytes=material.canonical_size_bytes, deadline=request.deadline,
                    )
                    while point is not None and point.material_ref == material.material_ref:
                        await self._checkpoint(state=state, deadline=request.deadline)
                        await self._evidence_content_store.stage_sealed_content(
                            attempt_ref=request.attempt_ref, content_digest=point.content_digest,
                            size_bytes=point.size_bytes, deadline=request.deadline,
                        )
                        pending_copies.append(point)
                        if len(pending_copies) == MAXIMUM_VECTOR_BATCH_ITEMS_V1:
                            await copy_batch()
                        point = await anext(sealed, None)
                    continue
                units_for_material = 0
                degraded_for_material = 0
                with self._content_reader.open_content(material=material) as content:
                    _require_content_matches_material(content, material=material)
                    await self._evidence_content_store.stage_material(
                        attempt_ref=state.claim.identity.attempt_ref, material=material,
                        content=content, deadline=request.deadline,
                    )
                    unit_iterator = self._evidence_builder.iter_units(
                        claim=state.claim,
                        binding=locked_binding,
                        material=material,
                        content=content,
                    )
                    async for unit in unit_iterator:
                        await self._checkpoint(state=state, deadline=request.deadline)
                        if isinstance(unit, BuildNonRetrievableSegmentV1):
                            if (
                                unit.material_ref != material.material_ref
                                or material.material_kind != "table"
                                or unit.content_byte_range.end_byte_exclusive > material.canonical_size_bytes
                                or non_retrievable and unit.material_ref == non_retrievable[-1].material_ref
                                and (unit.content_byte_range.start_byte
                                     < non_retrievable[-1].content_byte_range.end_byte_exclusive)
                            ):
                                raise _BuildExecutionRejected("build_non_retrievable_identity_invalid")
                            non_retrievable.append(unit)
                            degraded_for_material += 1
                            continue
                        _require_unit_binding(
                            unit,
                            claim=state.claim,
                            binding=locked_binding,
                            material=material,
                            expected_unit_ordinal=units_for_material,
                        )
                        _require_unit_content_matches_parent(
                            content,
                            unit=unit,
                            material=material,
                        )
                        pending_units.append(unit)
                        units_for_material += 1
                        if len(pending_units) == MAXIMUM_VECTOR_BATCH_ITEMS_V1:
                            state.claim, collection_schema_digest = await self._process_batch(
                                state=state,
                                deadline=request.deadline,
                                units=tuple(pending_units),
                                expected_collection_schema_digest=collection_schema_digest,
                            )
                            counters.evidence_units += len(pending_units)
                            counters.vector_batches += 1
                            pending_units.clear()
                    _require_content_unchanged(content)
                if units_for_material == 0 and degraded_for_material == 0:
                    raise _BuildExecutionRejected("vector_build_material_units_empty")

            next_cursor = page.next_after_material_ref
            if next_cursor is None:
                break
            if next_cursor in seen_page_cursors:
                raise _BuildExecutionRejected("vector_build_input_cursor_reused")
            seen_page_cursors.add(next_cursor)
            after_material_ref = next_cursor

        if point is not None:
            raise _BuildExecutionRejected("build_reuse_current_input_invalid")
        if pending_copies:
            await copy_batch()
        if receipts:
            await commit_receipts()
        if pending_units:
            state.claim, collection_schema_digest = await self._process_batch(
                state=state,
                deadline=request.deadline,
                units=tuple(pending_units),
                expected_collection_schema_digest=collection_schema_digest,
            )
            counters.evidence_units += len(pending_units)
            counters.vector_batches += 1
        if locked_binding is None or collection_schema_digest is None:
            raise _BuildExecutionRejected("vector_build_output_empty")

        require_build_degradation_transport_v1(claim=state.claim, segments=tuple(non_retrievable))

        await self._checkpoint(state=state, deadline=request.deadline)
        state.heartbeat_stop.set()
        async with state.database_lock:
            if state.database_write_in_flight:
                raise _BuildDatabaseStateUnknown("vector_build_database_result_unknown")
            revoke_result = await self._await_database_call(
                deadline=request.deadline,
                state=state,
                result_unknown_code="vector_build_success_revoke_result_unknown",
                call=lambda: self._completion.request_success_revoke(
                    claim=state.claim, non_retrievable_segments=tuple(non_retrievable),
                ),
            )
            _require_phase_result(revoke_result, claim=state.claim, expected_state="revoking")
            state.database_write_in_flight = False
        return VectorIndexBuildAttemptRevokeRequestedV1(
            claim=state.claim,
            binding=locked_binding,
            revoke_result=revoke_result,
            page_count=counters.pages,
            material_count=counters.materials,
            evidence_unit_count=counters.evidence_units,
            vector_batch_count=counters.vector_batches,
            collection_schema_digest=collection_schema_digest,
        )

    async def _process_batch(
        self,
        *,
        state: _ClaimState,
        deadline: AbsoluteBuildDeadlineV1,
        units: tuple[BuildEvidenceUnitDraftV1, ...],
        expected_collection_schema_digest: str | None,
    ) -> tuple[BuildAttemptClaimV1, str]:
        """严格串行生成、写入并逐批追加目录证据，途中不发布完成态。"""

        ordered_units = tuple(sorted(units, key=lambda item: uuid.UUID(item.evidence_unit_ref).bytes))
        batch_materials = {unit.evidence_unit_ref: unit.material_ref for unit in ordered_units}
        if len(batch_materials) != len(ordered_units):
            raise VectorBuildIntegrityError("vector_build_evidence_ref_reused")
        _require_bounded_parent_graph(ordered_units, batch_materials=batch_materials)

        publication_ref = ordered_units[0].evidence_unit_ref
        objects = normalize_cas_publication_objects_v1(
            CasPublicationObjectV1(_sha256_ref(unit.content_digest), len(unit.text.encode("utf-8")))
            for unit in ordered_units
        )
        async with state.database_lock:
            if state.database_write_in_flight:
                raise _BuildDatabaseStateUnknown("vector_build_database_result_unknown")
            await self._await_database_call(
                deadline=deadline,
                phase_deadline_ns=state.claim.heartbeat_boottime_ns + _HEARTBEAT_STALE_AFTER_NS,
                state=state,
                result_unknown_code="vector_build_publication_result_unknown",
                call=lambda: self._completion.register_publication(
                    claim=state.claim,
                    publication_ref=publication_ref,
                    objects=objects,
                ),
            )
            state.database_write_in_flight = False

        persisted_units = await self._persist_batch_contents(
            state=state,
            deadline=deadline,
            units=ordered_units,
        )

        embedding_inputs = tuple(_embedding_input(persisted.draft) for persisted in persisted_units)
        await self._checkpoint(state=state, deadline=deadline)
        self._storage_capacity.observe_capacity().require_persistent_write()
        with observe_runtime_phase_v1("vector_reuse"):
            reused = await self._reuse_reader.read_batch(
                claim=state.claim, units=ordered_units, inputs=embedding_inputs, deadline=deadline,
            )
        if (type(reused) is not tuple or len(reused) != len(embedding_inputs)
                or any(result.evidence_unit_ref != item.evidence_unit_ref
                       for result, item in zip(reused, embedding_inputs, strict=True))):
            raise VectorBuildIntegrityError("build_reuse_result_binding_invalid")
        missing = tuple(item for item, result in zip(embedding_inputs, reused, strict=True) if result.vector is None)
        computed: tuple[DocumentEmbeddingResultV1, ...] = ()
        with observe_runtime_phase_v1("embedding"):
            if missing:
                computed = await self._embedding.embed_documents(
                    DocumentEmbeddingBatchV1(items=missing, deadline=deadline)
                )
                _require_embedding_results(computed, expected_inputs=missing)
        computed_by_ref = {item.evidence_unit_ref: item for item in computed}
        embedding_results = tuple(
            DocumentEmbeddingResultV1(item.evidence_unit_ref, item.dense_input_digest, result.vector)
            if result.vector is not None else computed_by_ref[item.evidence_unit_ref]
            for item, result in zip(embedding_inputs, reused, strict=True)
        )
        reasons: dict[str, int] = {}
        for result in reused:
            if result.reason is not BuildReuseReasonV1.REUSED:
                reasons[result.reason.value] = reasons.get(result.reason.value, 0) + 1
        reuse_summary = BuildReuseSummaryV1(len(embedding_inputs) - len(missing), len(missing), reasons)
        await self._checkpoint(state=state, deadline=deadline)
        _require_embedding_results(embedding_results, expected_inputs=embedding_inputs)

        points = tuple(
            _vector_point(persisted, result=result, input_text=embedding_input.text, claim=state.claim)
            for persisted, result, embedding_input in zip(
                persisted_units,
                embedding_results,
                embedding_inputs,
                strict=True,
            )
        )
        self._storage_capacity.observe_capacity().require_persistent_write()
        with observe_runtime_phase_v1("vector_write"):
            vector_batch_write_result = await self._writer.write_batch(
                VectorWriteBatchRequestV1(
                    attempt=state.claim.identity,
                    points=points,
                    deadline=deadline,
                )
            )
        await self._checkpoint(state=state, deadline=deadline)
        collection_schema_digest = _require_vector_batch_write_result(
            vector_batch_write_result,
            claim=state.claim,
            expected_point_refs=tuple(unit.evidence_unit_ref for unit in ordered_units),
            expected_collection_schema_digest=expected_collection_schema_digest,
        )

        evidence_rows = tuple(
            _evidence_row(
                persisted,
                claim=state.claim,
                point_write_digest=point_digest,
                retrieval_input_digest=embedding_input.dense_input_digest,
            )
            for persisted, point_digest, embedding_input in zip(
                persisted_units, vector_batch_write_result.point_write_digests, embedding_inputs, strict=True
            )
        )
        async with state.database_lock:
            if state.database_write_in_flight:
                raise _BuildDatabaseStateUnknown("vector_build_database_result_unknown")
            self._storage_capacity.observe_capacity().require_persistent_write()
            with observe_runtime_phase_v1("catalog_append"):
                append_result = await self._await_database_call(
                    deadline=deadline,
                    phase_deadline_ns=state.claim.heartbeat_boottime_ns + _HEARTBEAT_STALE_AFTER_NS,
                    state=state,
                    result_unknown_code="vector_build_evidence_append_result_unknown",
                    call=lambda: self._completion.append_evidence_batch(
                        claim=state.claim,
                        evidence_units=evidence_rows,
                        publication_ref=publication_ref,
                        reuse_summary=reuse_summary,
                    ),
                )
            _require_phase_result(append_result, claim=state.claim, expected_state="running")
            state.database_write_in_flight = False
        await self._checkpoint(state=state, deadline=deadline)
        return state.claim, collection_schema_digest

    async def _persist_batch_contents(
        self,
        *,
        state: _ClaimState,
        deadline: AbsoluteBuildDeadlineV1,
        units: tuple[BuildEvidenceUnitDraftV1, ...],
    ) -> tuple[_PersistedEvidenceUnitV1, ...]:
        """逐项 create-if-absent 写入并独立回读；额外内存始终受单项上限约束。"""

        persisted_units: list[_PersistedEvidenceUnitV1] = []
        for unit in units:
            await self._checkpoint(state=state, deadline=deadline)
            content_bytes = unit.text.encode("utf-8", errors="strict")
            content_object_ref = _sha256_ref(unit.content_digest)
            request = BuildEvidenceContentCreateRequestV1(
                space_ref=unit.space_ref,
                knowledge_version_ref=unit.knowledge_version_ref,
                attempt_ref=unit.attempt_ref,
                worker_start_ref=unit.worker_start_ref,
                source_snapshot_ref=unit.source_snapshot_ref,
                build_input_digest=unit.build_input_digest,
                material_ref=unit.material_ref,
                evidence_unit_ref=unit.evidence_unit_ref,
                content_object_ref=content_object_ref,
                content_digest=unit.content_digest,
                size_bytes=len(content_bytes),
                deadline=deadline,
            )
            write_result = await self._evidence_content_store.create_if_absent(
                request=request,
                content_chunks=_iter_bytes_chunks(content_bytes),
            )
            await self._checkpoint(state=state, deadline=deadline)
            _require_content_write_result(write_result, request=request)
            async with self._evidence_content_store.open_readback(
                request=request,
                write_result=write_result,
            ) as readback:
                _require_content_readback(readback, request=request)
            await self._checkpoint(state=state, deadline=deadline)
            persisted_units.append(
                _PersistedEvidenceUnitV1(
                    draft=unit,
                    content_object_ref=content_object_ref,
                    required_relations_digest=_required_relations_digest(unit),
                )
            )
        return tuple(persisted_units)

    async def _checkpoint(
        self,
        *,
        state: _ClaimState,
        deadline: AbsoluteBuildDeadlineV1,
        skip_if_heartbeat_stopped: bool = False,
    ) -> None:
        """核对绝对截止，并按 30 秒节奏续持且拒绝 300 秒旧身份。"""

        async with state.database_lock:
            if skip_if_heartbeat_stopped and state.heartbeat_stop.is_set():
                return
            if state.database_write_in_flight:
                raise _BuildDatabaseStateUnknown("vector_build_database_result_unknown")
            now_ns = self._read_monotonic_ns()
            deadline.remaining_seconds(monotonic_now_ns=now_ns)
            elapsed_ns = now_ns - state.claim.heartbeat_boottime_ns
            if elapsed_ns < 0:
                raise VectorBuildUnavailable("vector_build_boottime_regressed")
            if elapsed_ns >= _HEARTBEAT_STALE_AFTER_NS:
                raise VectorBuildUnavailable("vector_build_heartbeat_stale")
            if elapsed_ns < _HEARTBEAT_INTERVAL_NS:
                return
            previous = state.claim
            renewed = await self._await_database_call(
                deadline=deadline,
                phase_deadline_ns=previous.heartbeat_boottime_ns + _HEARTBEAT_STALE_AFTER_NS,
                state=state,
                result_unknown_code="vector_build_heartbeat_result_unknown",
                call=lambda: self._authority.heartbeat(
                    claim=previous,
                    heartbeat_boottime_ns=now_ns,
                ),
            )
            _require_renewed_claim(renewed, previous=previous, expected_heartbeat_boottime_ns=now_ns)
            state.claim = renewed
            state.database_write_in_flight = False
            deadline.remaining_seconds(monotonic_now_ns=self._read_monotonic_ns())

    async def _request_failure_revoke(
        self,
        *,
        state: _ClaimState,
        deadline: AbsoluteBuildDeadlineV1,
        failure_code: str,
    ) -> BuildAttemptPhaseResultV1:
        """在同一绝对截止内请求失败清理，并核对仍是同一任务。"""

        async with state.database_lock:
            if state.database_write_in_flight:
                raise _BuildDatabaseStateUnknown("vector_build_database_result_unknown")
            result = await self._await_database_call(
                deadline=deadline,
                state=state,
                result_unknown_code="vector_build_failure_revoke_result_unknown",
                call=lambda: self._completion.request_failure_revoke(
                    claim=state.claim,
                    failure_code=failure_code,
                ),
            )
            _require_phase_result(result, claim=state.claim, expected_state="revoking")
            state.database_write_in_flight = False
            return result

    async def _await_database_call(
        self,
        *,
        deadline: AbsoluteBuildDeadlineV1,
        phase_deadline_ns: int | None = None,
        state: _ClaimState | None,
        result_unknown_code: str,
        call: Callable[[], Awaitable[_DatabaseResultT]],
    ) -> _DatabaseResultT:
        """已领取后的单次事务自开始起限时，且不越过构建截止或传入的失联边界。"""

        now_ns = self._read_monotonic_ns()
        timeout_seconds = deadline.remaining_seconds(monotonic_now_ns=now_ns)
        if state is not None:
            timeout_seconds = min(timeout_seconds, _DATABASE_WRITE_MAX_SECONDS)
        if phase_deadline_ns is not None:
            phase_remaining_ns = phase_deadline_ns - now_ns
            if phase_remaining_ns <= 0:
                raise VectorBuildUnavailable("vector_build_heartbeat_stale")
            timeout_seconds = min(timeout_seconds, phase_remaining_ns / 1_000_000_000)
        try:
            async with asyncio.timeout(timeout_seconds):
                if state is not None:
                    state.database_write_in_flight = True
                return await call()
        except BuildAttemptWriteRejected:
            if state is not None:
                state.database_write_in_flight = False
            raise
        except Exception as error:
            raise _BuildDatabaseStateUnknown(result_unknown_code) from error

    def _read_monotonic_ns(self) -> int:
        """把单调时钟异常映射为构建不可用。"""

        try:
            value = self._monotonic_ns()
        except Exception as error:
            raise VectorBuildUnavailable("vector_build_boottime_unavailable") from error
        if type(value) is not int or value < 0:
            raise VectorBuildUnavailable("vector_build_boottime_unavailable")
        return value


def _require_content_matches_material(
    content: BuildMaterialContentHandlePort,
    *,
    material: BuildInputMaterialV1,
) -> None:
    """分别核对规范文档身份摘要，并流式重算正文对象的完整字节摘要。"""

    try:
        descriptor = content.descriptor
        size_bytes = content.size_bytes
        identity = (
            content.material_ref,
            content.canonical_document_ref,
            content.content_object_ref,
            content.canonical_document_digest,
        )
    except Exception as error:
        raise VectorBuildIntegrityError("vector_build_content_identity_unavailable") from error
    if type(descriptor) is not int or descriptor < 0:
        raise VectorBuildIntegrityError("vector_build_content_descriptor_invalid")
    if (
        type(material.canonical_size_bytes) is not int
        or type(size_bytes) is not int
        or material.canonical_size_bytes > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
        or size_bytes > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
    ):
        raise VectorBuildIntegrityError("vector_build_material_size_limit_exceeded")
    if type(size_bytes) is not int or size_bytes != material.canonical_size_bytes:
        raise VectorBuildIntegrityError("vector_build_content_size_mismatch")
    expected = (
        material.material_ref,
        material.canonical_document_ref,
        material.content_object_ref,
        material.canonical_digest,
    )
    if identity != expected:
        raise VectorBuildIntegrityError("vector_build_content_identity_mismatch")
    try:
        expected_content_digest = bytes.fromhex(material.content_object_ref.removeprefix("sha256:"))
    except ValueError as error:
        raise VectorBuildIntegrityError("vector_build_content_object_ref_invalid") from error
    if len(expected_content_digest) != 32:
        raise VectorBuildIntegrityError("vector_build_content_object_ref_invalid")
    content_digest = sha256()
    observed_size = 0
    try:
        content.verify_unchanged()
        for chunk in content.iter_chunks(chunk_size=_EVIDENCE_CONTENT_CHUNK_BYTES):
            if not isinstance(chunk, bytes) or not chunk:
                raise VectorBuildIntegrityError("vector_build_content_chunk_invalid")
            observed_size += len(chunk)
            if observed_size > material.canonical_size_bytes:
                raise VectorBuildIntegrityError("vector_build_content_size_mismatch")
            content_digest.update(chunk)
        content.verify_unchanged()
    except VectorBuildIntegrityError:
        raise
    except Exception as error:
        raise VectorBuildIntegrityError("vector_build_content_read_failed") from error
    if observed_size != material.canonical_size_bytes:
        raise VectorBuildIntegrityError("vector_build_content_size_mismatch")
    if content_digest.digest() != expected_content_digest:
        raise VectorBuildIntegrityError("vector_build_content_digest_mismatch")


def _require_content_unchanged(content: BuildMaterialContentHandlePort) -> None:
    """在分段结束后把稳定句柄身份变化归入完整性失败。"""

    try:
        content.verify_unchanged()
    except Exception as error:
        raise VectorBuildIntegrityError("vector_build_content_identity_changed") from error


def _require_unit_binding(
    unit: object,
    *,
    claim: BuildAttemptClaimV1,
    binding: BuildInputBindingV1,
    material: BuildInputMaterialV1,
    expected_unit_ordinal: int,
) -> BuildEvidenceUnitDraftV1:
    """拒绝旧任务、旧快照、另一配置或另一材料产生的分段结果。"""

    if not isinstance(unit, BuildEvidenceUnitDraftV1):
        raise VectorBuildIntegrityError("vector_build_evidence_unit_invalid")
    if (
        unit.space_ref != claim.identity.space_ref
        or unit.material_ref != material.material_ref
        or unit.source_ref != material.source_ref
        or unit.knowledge_version_ref != claim.knowledge_version_ref
        or unit.attempt_ref != claim.identity.attempt_ref
        or unit.worker_start_ref != claim.identity.worker_start_ref
        or unit.source_snapshot_ref != binding.source_snapshot_ref
        or unit.build_input_digest != binding.build_input_digest
    ):
        raise VectorBuildIntegrityError("vector_build_evidence_binding_mismatch")
    if unit.unit_ordinal != expected_unit_ordinal:
        raise VectorBuildIntegrityError("vector_build_evidence_ordinal_changed")
    if unit.parent_stable_locator_ref != material.stable_locator_ref:
        raise VectorBuildIntegrityError("vector_build_evidence_parent_locator_mismatch")
    if unit.content_byte_range.end_byte_exclusive > material.canonical_size_bytes:
        raise VectorBuildIntegrityError("vector_build_evidence_byte_range_out_of_bounds")
    return unit


def _require_unit_content_matches_parent(
    content: BuildMaterialContentHandlePort,
    *,
    unit: BuildEvidenceUnitDraftV1,
    material: BuildInputMaterialV1,
) -> None:
    """逐字节核对证据正文确实来自所登记的父正文范围。"""

    start_byte = unit.content_byte_range.start_byte
    end_byte_exclusive = unit.content_byte_range.end_byte_exclusive
    if end_byte_exclusive > material.canonical_size_bytes:
        raise VectorBuildIntegrityError("vector_build_evidence_byte_range_out_of_bounds")
    expected = unit.text.encode("utf-8", errors="strict")
    if len(expected) != end_byte_exclusive - start_byte:
        raise VectorBuildIntegrityError("vector_build_evidence_parent_bytes_mismatch")

    observed_size = 0
    try:
        content.verify_unchanged()
        for chunk in content.iter_range_chunks(
            start_byte=start_byte,
            end_byte_exclusive=end_byte_exclusive,
            chunk_size=_EVIDENCE_CONTENT_CHUNK_BYTES,
        ):
            if not isinstance(chunk, bytes) or not chunk or len(chunk) > _EVIDENCE_CONTENT_CHUNK_BYTES:
                raise VectorBuildIntegrityError("vector_build_evidence_parent_chunk_invalid")
            next_size = observed_size + len(chunk)
            if next_size > len(expected) or chunk != expected[observed_size:next_size]:
                raise VectorBuildIntegrityError("vector_build_evidence_parent_bytes_mismatch")
            observed_size = next_size
        content.verify_unchanged()
    except VectorBuildIntegrityError:
        raise
    except Exception as error:
        raise VectorBuildIntegrityError("vector_build_evidence_parent_read_failed") from error
    if observed_size != len(expected):
        raise VectorBuildIntegrityError("vector_build_evidence_parent_bytes_mismatch")


def _require_embedding_results(
    results: object,
    *,
    expected_inputs: tuple[DocumentEmbeddingInputV1, ...],
) -> tuple[DocumentEmbeddingResultV1, ...]:
    """要求向量结果与逻辑批逐项同序且摘要不变。"""

    if type(results) is not tuple or len(results) != len(expected_inputs):
        raise VectorBuildIntegrityError("vector_build_embedding_result_count_mismatch")
    for result, expected in zip(results, expected_inputs, strict=True):
        if not isinstance(result, DocumentEmbeddingResultV1):
            raise VectorBuildIntegrityError("vector_build_embedding_result_invalid")
        if (
            result.evidence_unit_ref != expected.evidence_unit_ref
            or result.dense_input_digest != expected.dense_input_digest
        ):
            raise VectorBuildIntegrityError("vector_build_embedding_result_mismatch")
    return results


def _require_bounded_parent_graph(
    units: tuple[BuildEvidenceUnitDraftV1, ...],
    *,
    batch_materials: Mapping[str, str],
) -> None:
    """用最多十六个节点核对同批父图；跨批边只允许指向数据库已提交节点。

    PostgreSQL 在每批事务中先核对非本批父引用已经存在于同一空间、版本、任务和
    材料，再写入本批父关系。因此跨批边只能从新节点指向更早提交的节点，不可能
    回指尚未出现的后继节点形成环。本函数只需对本批内部边执行完整三色遍历，
    无需为整个知识版本保留随证据数量增长的进程内映射。
    """

    unit_by_ref = {unit.evidence_unit_ref: unit for unit in units}
    for unit in units:
        parent_ref = unit.parent_unit_ref
        if parent_ref is not None and parent_ref in unit_by_ref and batch_materials[parent_ref] != unit.material_ref:
            raise VectorBuildIntegrityError("vector_build_parent_material_mismatch")

    states: dict[str, int] = {}

    def visit(evidence_ref: str) -> None:
        state = states.get(evidence_ref, 0)
        if state == 1:
            raise VectorBuildIntegrityError("vector_build_parent_cycle_detected")
        if state == 2:
            return
        states[evidence_ref] = 1
        parent_ref = unit_by_ref[evidence_ref].parent_unit_ref
        if parent_ref is not None and parent_ref in unit_by_ref:
            visit(parent_ref)
        states[evidence_ref] = 2

    for unit in units:
        visit(unit.evidence_unit_ref)


def _embedding_input(unit: BuildEvidenceUnitDraftV1) -> DocumentEmbeddingInputV1:
    """两个检索通道共用一次主行投影；规范正文及其存储身份保持独立。"""
    text = unit.retrieval_text if unit.unit_kind == "table_fragment" else (
        table_retrieval_text_v1(unit.text) if unit.unit_kind == "table" else unit.text
    )
    assert isinstance(text, str)
    return DocumentEmbeddingInputV1(
        evidence_unit_ref=unit.evidence_unit_ref, text=text,
        dense_input_digest=_sha256_ref(sha256(text.encode("utf-8")).digest()),
    )


def _vector_point(
    persisted: _PersistedEvidenceUnitV1,
    *,
    result: DocumentEmbeddingResultV1,
    input_text: str,
    claim: BuildAttemptClaimV1,
) -> BuildVectorPointV1:
    """把已核对分段与同序向量合成为中立写点。"""

    unit = persisted.draft
    identity_digest = _unit_identity_digest(persisted, claim=claim)
    return BuildVectorPointV1(
        evidence_unit_ref=unit.evidence_unit_ref,
        material_ref=unit.material_ref,
        source_ref=unit.source_ref,
        unit_identity_digest=identity_digest,
        dense_vector=result.vector,
        dense_input_digest=result.dense_input_digest,
        lexical_text=input_text,
        lexical_input_digest=result.dense_input_digest,
        required_relations_digest=persisted.required_relations_digest,
    )


def _evidence_row(
    persisted: _PersistedEvidenceUnitV1,
    *,
    claim: BuildAttemptClaimV1,
    point_write_digest: str,
    retrieval_input_digest: str,
) -> Mapping[str, object]:
    """形成 PostgreSQL 受控函数接受的精确证据字段。"""

    unit = persisted.draft
    row: dict[str, object] = {
        "content_byte_range": {
            "end_byte_exclusive": unit.content_byte_range.end_byte_exclusive,
            "start_byte": unit.content_byte_range.start_byte,
        },
        "content_digest_hex": unit.content_digest.hex(),
        "content_object_ref": persisted.content_object_ref,
        "evidence_unit_ref": unit.evidence_unit_ref,
        "material_ref": unit.material_ref,
        "point_write_digest_hex": point_write_digest.removeprefix("sha256:"),
        "retrieval_input_digest_hex": retrieval_input_digest.removeprefix("sha256:"),
        "parent_stable_locator_ref": unit.parent_stable_locator_ref,
        "required_relations_digest_hex": persisted.required_relations_digest.removeprefix("sha256:"),
        "stable_locator_ref": unit.stable_locator_ref,
        "token_count": unit.token_count,
        "token_range": {
            "end_token_exclusive": unit.token_range.end_token_exclusive,
            "start_token": unit.token_range.start_token,
        },
        "unit_identity_digest_hex": _unit_identity_digest(persisted, claim=claim).removeprefix("sha256:"),
        "unit_kind": unit.unit_kind,
        "unit_ordinal": unit.unit_ordinal,
    }
    if unit.parent_unit_ref is not None:
        row["parent_unit_ref"] = unit.parent_unit_ref
    return row


def _unit_identity_digest(
    persisted: _PersistedEvidenceUnitV1,
    *,
    claim: BuildAttemptClaimV1,
) -> str:
    """按数据库 ``knowledge_evidence_unit_identity_v3`` 精确字节域重算身份。"""

    unit = persisted.draft
    parent_ref_bytes = uuid.UUID(unit.parent_unit_ref).bytes if unit.parent_unit_ref is not None else bytes(16)
    identity_bytes = b"".join(
        (
            b"knowledge_evidence_unit_identity_v3",
            uuid.UUID(claim.knowledge_version_ref).bytes,
            uuid.UUID(claim.identity.attempt_ref).bytes,
            uuid.UUID(unit.material_ref).bytes,
            parent_ref_bytes,
            struct.pack("!q", unit.unit_ordinal),
            sha256(unit.unit_kind.encode("utf-8")).digest(),
            sha256(unit.stable_locator_ref.encode("utf-8")).digest(),
            sha256(unit.parent_stable_locator_ref.encode("utf-8")).digest(),
            struct.pack("!q", unit.token_range.start_token),
            struct.pack("!q", unit.token_range.end_token_exclusive),
            struct.pack("!q", unit.content_byte_range.start_byte),
            struct.pack("!q", unit.content_byte_range.end_byte_exclusive),
            sha256(persisted.content_object_ref.encode("utf-8")).digest(),
            unit.content_digest,
            bytes.fromhex(persisted.required_relations_digest.removeprefix("sha256:")),
            struct.pack("!q", unit.token_count),
        )
    )
    return "sha256:" + sha256(identity_bytes).hexdigest()


def _required_relations_digest(unit: BuildEvidenceUnitDraftV1) -> str:
    """按唯一冻结字节域派生关联摘要，不接受分段实现提供的自由值。"""

    digest = sha256(
        _REQUIRED_RELATIONS_DIGEST_DOMAIN + unit.build_input_digest + uuid.UUID(unit.material_ref).bytes
    ).digest()
    return _sha256_ref(digest)


def _sha256_ref(digest: bytes) -> str:
    """把已经核对的 32 字节摘要编码为内容寻址引用。"""

    if not isinstance(digest, bytes) or len(digest) != 32:
        raise VectorBuildIntegrityError("vector_build_digest_invalid")
    return "sha256:" + digest.hex()


async def _iter_bytes_chunks(content: bytes) -> AsyncIterator[bytes]:
    """用固定小块输出单个证据正文，并主动让独立心跳取得调度机会。"""

    for offset in range(0, len(content), _EVIDENCE_CONTENT_CHUNK_BYTES):
        yield content[offset : offset + _EVIDENCE_CONTENT_CHUNK_BYTES]
        await asyncio.sleep(0)


def _require_content_write_result(
    write_result: object,
    *,
    request: BuildEvidenceContentCreateRequestV1,
) -> EvidenceContentWriteResultV1:
    """核对内容存储写入结果仍绑定本单元、同摘要和精确长度。"""

    if not isinstance(write_result, EvidenceContentWriteResultV1):
        raise VectorBuildIntegrityError("vector_build_content_vector_batch_write_result_invalid")
    if (
        write_result.evidence_unit_ref != request.evidence_unit_ref
        or write_result.content_object_ref != request.content_object_ref
        or write_result.content_digest != request.content_digest
        or write_result.size_bytes != request.size_bytes
        or write_result.created_or_verified is not True
    ):
        raise VectorBuildIntegrityError("vector_build_content_vector_batch_write_result_mismatch")
    return write_result


def _require_content_readback(
    readback: EvidenceContentReadbackHandlePort,
    *,
    request: BuildEvidenceContentCreateRequestV1,
) -> None:
    """从独立稳定句柄流式重算 CAS 对象，拒绝只相信写入结果。"""

    try:
        descriptor = readback.descriptor
        size_bytes = readback.size_bytes
        identity = (readback.content_object_ref, readback.content_digest)
    except Exception as error:
        raise VectorBuildIntegrityError("vector_build_content_readback_identity_unavailable") from error
    if type(descriptor) is not int or descriptor < 0:
        raise VectorBuildIntegrityError("vector_build_content_readback_descriptor_invalid")
    if size_bytes != request.size_bytes:
        raise VectorBuildIntegrityError("vector_build_content_readback_size_mismatch")
    if identity != (request.content_object_ref, request.content_digest):
        raise VectorBuildIntegrityError("vector_build_content_readback_identity_mismatch")

    digest = sha256()
    observed_size = 0
    try:
        readback.verify_unchanged()
        for chunk in readback.iter_chunks(chunk_size=_EVIDENCE_CONTENT_CHUNK_BYTES):
            if not isinstance(chunk, bytes) or not chunk:
                raise VectorBuildIntegrityError("vector_build_content_readback_chunk_invalid")
            observed_size += len(chunk)
            if observed_size > request.size_bytes:
                raise VectorBuildIntegrityError("vector_build_content_readback_size_mismatch")
            digest.update(chunk)
        readback.verify_unchanged()
    except VectorBuildIntegrityError:
        raise
    except Exception as error:
        raise VectorBuildIntegrityError("vector_build_content_readback_failed") from error
    if observed_size != request.size_bytes:
        raise VectorBuildIntegrityError("vector_build_content_readback_size_mismatch")
    if digest.digest() != request.content_digest:
        raise VectorBuildIntegrityError("vector_build_content_readback_digest_mismatch")


def _require_vector_batch_write_result(
    write_result: object,
    *,
    claim: BuildAttemptClaimV1,
    expected_point_refs: tuple[str, ...],
    expected_collection_schema_digest: str | None,
) -> str:
    """拒绝另一尝试、集合、点批或变化的集合模式写入结果。"""

    if not isinstance(write_result, VectorBatchWriteResultV1):
        raise VectorBuildIntegrityError("vector_build_vector_batch_write_result_invalid")
    if (
        write_result.attempt_ref != claim.identity.attempt_ref
        or write_result.collection_ref != claim.identity.collection_ref
        or write_result.point_refs != expected_point_refs
    ):
        raise VectorBuildIntegrityError("vector_build_vector_batch_write_result_mismatch")
    if (
        expected_collection_schema_digest is not None
        and write_result.collection_schema_digest != expected_collection_schema_digest
    ):
        raise VectorBuildIntegrityError("vector_build_collection_schema_changed")
    return write_result.collection_schema_digest


def _require_claim_matches_request(
    claim: object,
    *,
    request: BuildAttemptRunRequestV1,
    authority_binding: KnowledgeBuildIdentityContextBindingV1,
) -> BuildAttemptClaimV1:
    """核对数据库领取结果仍是调用方指定的唯一任务和工作器。"""

    if not isinstance(claim, BuildAttemptClaimV1):
        raise VectorBuildIntegrityError("vector_build_claim_invalid")
    if (
        claim.identity.space_ref != request.space_ref
        or claim.identity.attempt_ref != request.attempt_ref
        or claim.identity.worker_start_ref != request.worker_start_ref
        or claim.identity.space_ref != authority_binding.space_ref
        or claim.identity.attempt_ref != authority_binding.attempt_ref
        or claim.identity.collection_ref != authority_binding.collection_ref
        or claim.identity.writer_credential_ref != authority_binding.writer_credential_ref
        or claim.identity.credential_expires_at != authority_binding.credential_expires_at
        or claim.knowledge_version_ref != authority_binding.knowledge_version_ref
        or claim.created_operation_ref != authority_binding.operation_ref
    ):
        raise VectorBuildIntegrityError("vector_build_claim_identity_mismatch")
    return claim


def _require_build_input_binding_authority(
    binding: BuildInputBindingV1,
    *,
    authority_binding: KnowledgeBuildIdentityContextBindingV1,
) -> None:
    """在读取正文或调用外部服务前核对数据库构建输入仍属于密封任务。"""

    if (
        binding.knowledge_version_ref != authority_binding.knowledge_version_ref
        or binding.source_snapshot_ref != authority_binding.source_snapshot_ref
        or "sha256:" + binding.build_input_digest.hex() != authority_binding.build_input_digest
        or binding.built_access_revision != authority_binding.built_access_revision
    ):
        raise _BuildExecutionRejected("vector_build_authority_binding_changed")


def _require_renewed_claim(
    renewed: object,
    *,
    previous: BuildAttemptClaimV1,
    expected_heartbeat_boottime_ns: int,
) -> BuildAttemptClaimV1:
    """续持只能改变心跳值，不能替换集合、凭据、版本或创建操作。"""

    if not isinstance(renewed, BuildAttemptClaimV1):
        raise VectorBuildIntegrityError("vector_build_heartbeat_result_invalid")
    if (
        renewed.identity != previous.identity
        or renewed.knowledge_version_ref != previous.knowledge_version_ref
        or renewed.created_operation_ref != previous.created_operation_ref
        or renewed.heartbeat_boottime_ns != expected_heartbeat_boottime_ns
    ):
        raise VectorBuildIntegrityError("vector_build_heartbeat_identity_changed")
    return renewed


def _require_phase_result(
    result: object,
    *,
    claim: BuildAttemptClaimV1,
    expected_state: str,
) -> BuildAttemptPhaseResultV1:
    """核对目录追加或撤销结果保持完整任务身份。"""

    if not isinstance(result, BuildAttemptPhaseResultV1):
        raise VectorBuildIntegrityError("vector_build_phase_result_invalid")
    identity = claim.identity
    if (
        result.space_ref != identity.space_ref
        or result.attempt_ref != identity.attempt_ref
        or result.knowledge_version_ref != claim.knowledge_version_ref
        or result.collection_ref != identity.collection_ref
        or result.writer_credential_ref != identity.writer_credential_ref
        or result.credential_expires_at != identity.credential_expires_at
        or result.worker_start_ref != identity.worker_start_ref
        or result.heartbeat_boottime_ns != claim.heartbeat_boottime_ns
        or result.created_operation_ref != claim.created_operation_ref
        or result.started_at != identity.started_at
        or result.state != expected_state
    ):
        raise VectorBuildIntegrityError("vector_build_phase_result_mismatch")
    return result


def _failure_code(error: Exception) -> str:
    """把内部和上游异常压缩到数据库允许的固定失败码。"""

    if isinstance(error, BuildAttemptWriteRejected):
        return "vector_build_database_rejected"
    if isinstance(error, _BuildExecutionRejected):
        return error.failure_code
    if isinstance(error, VectorBuildResultUnknown):
        return "vector_build_result_unknown"
    if isinstance(error, VectorBuildIntegrityError):
        return "vector_build_integrity_failed"
    if isinstance(error, VectorBuildUnavailable | StorageCapacityUnavailable):
        return "vector_build_unavailable"
    if isinstance(error, KnowledgeContractError):
        return "vector_build_contract_invalid"
    return "vector_build_execution_failed"
