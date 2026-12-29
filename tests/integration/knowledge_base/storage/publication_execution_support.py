"""发布旅程的确定性外部边界；控制、构建、封存、授权及事务使用实际实现。"""

from __future__ import annotations

import hashlib
import importlib
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, new_uuidv7_v1
from knowledge_base.adapters.postgres.build_attempts import (
    PostgresBuildAttemptAuthority,
    PostgresBuildAttemptCompletion,
)
from knowledge_base.adapters.postgres.build_finalization import PostgresBuildFinalizationReader
from knowledge_base.adapters.postgres.build_input import PostgresBuildInputReader
from knowledge_base.adapters.postgres.connection import _raise_sanitized_postgres_error
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.application.build.coverage import BuildCoverageVerifierV1
from knowledge_base.application.build.evidence_unit_builder import DeterministicEvidenceUnitBuilderV1
from knowledge_base.application.build.finalization import KnowledgeBuildFinalizationServiceV1
from knowledge_base.application.build.operation_runner import _resolve_initial_binding
from knowledge_base.application.build.vector_index_attempt import (
    BuildAttemptRunRequestV1,
    VectorIndexBuildAttemptRunnerV1,
)
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceContentCreateRequestV1,
    EvidenceContentWriteResultV1,
)
from knowledge_base.domain.build.build_input import BuildInputMaterialV1
from knowledge_base.domain.build.build_inventory import VectorInventoryAccumulatorV1
from knowledge_base.domain.build.build_reuse import (
    BuildReuseReasonV1,
    BuildVectorReuseResultV1,
    SealedFileCopyBatchV1,
    SealedFilePointV1,
)
from knowledge_base.domain.build.vector_build import (
    AbsoluteBuildDeadlineV1,
    DenseVectorV1,
    DocumentEmbeddingBatchV1,
    DocumentEmbeddingResultV1,
    VectorBatchWriteResultV1,
    VectorWriteBatchRequestV1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.governance.control import KnowledgeVersionBuildProcessingRequestV1, OperationStatusV1
from knowledge_base.ports.operation_authority import OperationAuthorityGuardPortV1
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness
from tests.unit.knowledge_base._storage_capacity_test_support import MutableStorageCapacityV1
from tests.unit.knowledge_base.import_processing._xlsx_native_evidence_test_support import _ScalarTokenizer
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _BODY


def bind_test_connections(monkeypatch: pytest.MonkeyPatch, pg: _Pg18Harness) -> None:
    """只替换固定部署凭据解析；角色、SQL、事务与生产错误转换均保留。"""

    @asynccontextmanager
    async def connection(profile: PostgresCredentialProfileV1, **_binding: object) -> AsyncIterator[Any]:
        roles = {
            PostgresCredentialProfileV1.CONTROL_SERVICE: "control",
            PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE: "import_build",
        }
        try:
            async with await pg.connect_async(roles[profile]) as opened:
                yield opened
        except pg.driver.Error as error:
            _raise_sanitized_postgres_error(error)

    for module in (
        "control",
        "publication",
        "processing",
        "build_attempts",
        "build_input",
        "build_finalization",
        "cas_publication",
        "operation_authority",
        "import_catalog",
        "import_claim_window",
    ):
        monkeypatch.setattr(
            importlib.import_module("knowledge_base.adapters.postgres." + module),
            "open_postgres_async_transaction_connection",
            connection,
        )


class _Bytes:
    """不可变正文句柄替身，实际构建器仍独立重算摘要和长度。"""

    descriptor = 11

    def __init__(self, raw: bytes, material: BuildInputMaterialV1 | None = None) -> None:
        self.raw, self.size_bytes = raw, len(raw)
        self.content_digest = hashlib.sha256(raw).digest()
        self.content_object_ref = "sha256:" + self.content_digest.hex()
        if material is not None:
            self.material_ref, self.canonical_document_ref = material.material_ref, material.canonical_document_ref
            self.canonical_document_digest = material.canonical_digest

    def iter_chunks(self, *, chunk_size: int = 65536) -> Iterator[bytes]:
        for start in range(0, len(self.raw), chunk_size):
            yield self.raw[start : start + chunk_size]

    def iter_range_chunks(
        self, *, start_byte: int, end_byte_exclusive: int, chunk_size: int = 65536
    ) -> Iterator[bytes]:
        assert 0 <= start_byte < end_byte_exclusive <= self.size_bytes
        for start in range(start_byte, end_byte_exclusive, chunk_size):
            yield self.raw[start : min(end_byte_exclusive, start + chunk_size)]

    def verify_unchanged(self) -> None:
        assert len(self.raw) == self.size_bytes and hashlib.sha256(self.raw).digest() == self.content_digest


class SimulatedContent:
    """内存 CAS 与只读封存树；不创建生产目录或伪造数据库证据。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    @contextmanager
    def open_content(self, *, material: BuildInputMaterialV1) -> Iterator[Any]:
        yield _Bytes((_BODY * 2).encode(), material)

    async def stage_sealed_content(
        self, *, attempt_ref: str, content_digest: str, size_bytes: int, deadline: AbsoluteBuildDeadlineV1,
    ) -> None:
        assert attempt_ref and deadline.monotonic_deadline_ns > 0
        assert len(self.objects[content_digest]) == size_bytes

    async def stage_material(
        self, *, attempt_ref: str, material: BuildInputMaterialV1, content: Any, deadline: AbsoluteBuildDeadlineV1
    ) -> None:
        raw = b"".join(content.iter_chunks())
        assert attempt_ref and deadline.monotonic_deadline_ns > 0
        assert hashlib.sha256(raw).digest() == material.material_content_digest
        self.objects["sha256:" + hashlib.sha256(raw).hexdigest()] = raw

    async def create_if_absent(
        self, *, request: BuildEvidenceContentCreateRequestV1, content_chunks: AsyncIterator[bytes]
    ) -> EvidenceContentWriteResultV1:
        raw = b"".join([chunk async for chunk in content_chunks])
        assert len(raw) == request.size_bytes and hashlib.sha256(raw).digest() == request.content_digest
        assert self.objects.setdefault(request.content_object_ref, raw) == raw
        return EvidenceContentWriteResultV1(
            request.evidence_unit_ref, request.content_object_ref, request.content_digest, request.size_bytes, True
        )

    @asynccontextmanager
    async def open_readback(
        self, *, request: BuildEvidenceContentCreateRequestV1, write_result: EvidenceContentWriteResultV1
    ) -> AsyncIterator[Any]:
        assert request.content_object_ref == write_result.content_object_ref
        yield _Bytes(self.objects[request.content_object_ref])

    def verify(self, *, expected_objects: Mapping[str, int], **_identity: str) -> None:
        assert {ref: len(raw) for ref, raw in self.objects.items()} == expected_objects

    @contextmanager
    def open_materials(self, **_identity: str) -> Iterator[Callable[[str, int], bytes]]:
        yield self._read_object

    def _read_object(self, content_object_ref: str, expected_size_bytes: int) -> bytes:
        raw = self.objects[content_object_ref]
        assert len(raw) == expected_size_bytes and "sha256:" + hashlib.sha256(raw).hexdigest() == content_object_ref
        return raw


class SimulatedVectors:
    """返回确定性向量，并独立保留写入清单供撤权时回读；不连接模型或 Qdrant。"""

    schema = "sha256:" + "91" * 32

    sealed: tuple[SealedFilePointV1, ...] = ()

    def __init__(self) -> None:
        self.points: dict[str, tuple[Any, str]] = {}

    async def embed_documents(self, batch: DocumentEmbeddingBatchV1) -> tuple[DocumentEmbeddingResultV1, ...]:
        return tuple(
            DocumentEmbeddingResultV1(
                item.evidence_unit_ref, item.dense_input_digest, DenseVectorV1((1.0,) + (0.0,) * 1023, dimension=1024)
            )
            for item in batch.items
        )

    async def sealed_points(self, claim: BuildAttemptClaimV1) -> AsyncIterator[SealedFilePointV1]:
        for point in self.sealed:
            yield point

    async def read_batch(self, **values: Any) -> tuple[BuildVectorReuseResultV1, ...]:
        return tuple(
            BuildVectorReuseResultV1(item.evidence_unit_ref, BuildReuseReasonV1.NO_BASE) for item in values["inputs"]
        )

    async def copy_sealed(self, batch: SealedFileCopyBatchV1) -> tuple[str, tuple[str, ...]]:
        raise AssertionError("此次构建没有文件级复用点")

    async def write_batch(self, request: VectorWriteBatchRequestV1) -> VectorBatchWriteResultV1:
        digests = tuple(
            "sha256:" + hashlib.sha256(item.evidence_unit_ref.encode()).hexdigest() for item in request.points
        )
        self.points.update(
            {point.evidence_unit_ref: (point, digest) for point, digest in zip(request.points, digests, strict=True)}
        )
        return VectorBatchWriteResultV1(
            request.attempt.attempt_ref,
            request.attempt.collection_ref,
            tuple(point.evidence_unit_ref for point in request.points),
            self.schema,
            "sha256:" + hashlib.sha256(canonical_json_bytes_v1({"points": list(digests)})).hexdigest(),
            digests,
            False,
            0,
        )

    def inventory(self, collection: str) -> tuple[int, str, str]:
        accumulator = VectorInventoryAccumulatorV1(collection)
        for reference, (point, digest) in sorted(self.points.items()):
            accumulator.append(
                point_ref=reference,
                material_ref=point.material_ref,
                source_ref=point.source_ref,
                unit_identity_digest=point.unit_identity_digest,
                dense_input_digest=point.dense_input_digest,
                lexical_input_digest=point.lexical_input_digest,
                required_relations_digest=point.required_relations_digest,
                point_write_digest=digest,
            )
        return accumulator.result()


class SimulatedPublicationExecution:
    """外部执行替身通过真实受理/完成函数回报；禁止直接更新业务状态。"""

    def __init__(
        self, pg: _Pg18Harness, control: PostgresControlOperationRepository, authority: OperationAuthorityGuardPortV1
    ) -> None:
        self.pg, self.control, self.authority = pg, control, authority
        self.content, self.vectors = SimulatedContent(), SimulatedVectors()
        self.endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
        self.executed: set[str] = set()

    def drain(self, operation: str) -> bool:
        """实际领取和完成 outbox；只合成向量及本地清理边界的可核验回执。"""
        completed = False
        for kind in ("kb-qdrant-control-once", "kb-deletion-once", "kb-qdrant-control-once"):
            for _ in range(16):
                with self.pg.connect("control") as connection, connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT outbox_ref,operation_ref,payload "
                        "FROM kb_control.claim_outbox_task_v1('claim_next',%s,NULL)",
                        (kind,),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        break
                    reference, owner, payload = row
                    assert str(owner) == operation, "隔离旅程不能领取其他操作"
                    if kind == "kb-qdrant-control-once":
                        result: dict[str, object] = {
                            "action_code": payload["action_code"],
                            "target_ref": payload["target_ref"],
                            "requested_postcondition_matches": True,
                        }
                        if payload["action_code"] == "writer_credential_revoke":
                            count, projection, writes = self.vectors.inventory(payload["collection_ref"])
                            result.update(
                                {
                                    key: payload[key]
                                    for key in ("attempt_ref", "collection_ref", "writer_credential_ref")
                                }
                            )
                            result.update(
                                writer_credential_negative_probe_verified=True,
                                collection_schema_digest=self.vectors.schema,
                                point_evidence_inventory_digest=projection,
                                qdrant_record_inventory_digest=writes,
                                qdrant_record_count=str(count),
                            )
                        result["observed_postcondition_digest"] = (
                            "sha256:" + hashlib.sha256(canonical_json_bytes_v1(result)).hexdigest()
                        )
                    else:
                        result = {key: payload[key] for key in ("obligation_ref", "target_kind", "target_ref")}
                        result.update(
                            target_absent=True,
                            absence_probe_digest="sha256:"
                            + hashlib.sha256(canonical_json_bytes_v1(result)).hexdigest(),
                        )
                    raw = canonical_json_bytes_v1(result)
                    cursor.execute(
                        "SELECT state FROM kb_control.complete_outbox_task_v1(%s,'succeeded',%s,%s::jsonb,NULL,NULL)",
                        (reference, hashlib.sha256(raw).digest(), raw.decode()),
                    )
                    assert cursor.fetchone() == ("succeeded",)
                    completed = True
        return completed

    async def wake(self, status: OperationStatusV1) -> bool:
        """每次唤醒执行同一操作的现有链，已完成构建只读取结果。"""
        operation = status.operation_ref
        if status.command_type.value != "knowledge_version.build.v1":
            return self.drain(operation)
        self.drain(operation)
        completion = PostgresBuildAttemptCompletion(endpoints=self.endpoints)
        if operation not in self.executed:
            binding = _resolve_initial_binding(
                KnowledgeVersionBuildProcessingRequestV1(operation), await self.control.read_operation_status(operation)
            )
            tokenizer = _ScalarTokenizer()
            runner = VectorIndexBuildAttemptRunnerV1(
                authority=PostgresBuildAttemptAuthority(endpoints=self.endpoints),
                completion=completion,
                input_reader=PostgresBuildInputReader(endpoints=self.endpoints),
                content_reader=self.content,
                evidence_content_store=self.content,
                evidence_builder=DeterministicEvidenceUnitBuilderV1(
                    tokenizer=tokenizer, tokenizer_identity=tokenizer.identity
                ),
                embedding=self.vectors,
                reuse_reader=self.vectors,
                writer=self.vectors,
                storage_capacity=MutableStorageCapacityV1(),
                authority_binding=binding,
                monotonic_ns=time.monotonic_ns,
            )
            await runner.run(
                BuildAttemptRunRequestV1(
                    binding.space_ref,
                    binding.attempt_ref,
                    new_uuidv7_v1(),
                    AbsoluteBuildDeadlineV1(time.monotonic_ns() + 20_000_000_000),
                )
            )
            self.executed.add(operation)
            self.drain(operation)
        current = await self.control.read_operation_status(operation)
        attempt = current.status_detail.to_json_object()["build_attempt"]
        assert isinstance(attempt, dict)
        tokenizer = _ScalarTokenizer()
        await KnowledgeBuildFinalizationServiceV1(
            reader=PostgresBuildFinalizationReader(endpoints=self.endpoints),
            completion=completion,
            canonical=self.content,
            coverage_factory=lambda: BuildCoverageVerifierV1(
                tokenizer=tokenizer, tokenizer_identity=tokenizer.identity
            ),
            ref_factory=new_uuidv7_v1,
            operation_authority=self.authority,
        ).finalize(operation_ref=operation, attempt_ref=str(attempt["attempt_ref"]))
        finalized = await self.control.read_operation_status(operation)
        assert not finalized.failure_code, finalized
        return True
