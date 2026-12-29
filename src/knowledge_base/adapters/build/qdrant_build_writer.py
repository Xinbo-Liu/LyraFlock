"""按冻结字段核对 Qdrant 集合，并安全写入一次构建任务的证据点。"""

from __future__ import annotations

import asyncio
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.qdrant.collection_schema import (
    expected_collection_schema_v1,
    fixed_bm25_options_v1,
    read_collection_schema_v1,
)
from knowledge_base.adapters.qdrant.point_protocol import (
    _LEXICAL_MODEL,
    _PAYLOAD_FIELDS,
    _VECTOR_FIELDS,
    _finite_float32_bytes,
    _float32_values_and_bytes,
    _object,
    _point_write_digest,
    _raw_digest,
    _require_sparse_vector_v1,
    _uuid_bytes,
    rebind_sealed_file_point_v1,
)
from knowledge_base.adapters.qdrant.protocol import (
    QdrantBuildClientPort,
    QdrantCredentialError,
    QdrantJsonObjectV1,
    QdrantRequestRejected,
    QdrantUpsertResultUnknown,
    QdrantUpstreamUnavailable,
    ValidatedQdrantWriterJwtV1,
    load_fixed_qdrant_writer_jwt_v1,
)
from knowledge_base.domain.build.build_reuse import SealedFileCopyBatchV1
from knowledge_base.domain.build.vector_build import (
    BuildAttemptIdentityV1,
    BuildVectorPointV1,
    VectorBatchWriteResultV1,
    VectorBuildIntegrityError,
    VectorBuildResultUnknown,
    VectorBuildUnavailable,
    VectorWriteBatchRequestV1,
)

__all__ = [
    "QdrantBuildWriterAdapterV1",
]


type CredentialLoader = Callable[[BuildAttemptIdentityV1], ValidatedQdrantWriterJwtV1]

_BATCH_WRITE_ALGORITHM: Final[bytes] = b"qdrant_evidence_batch_write_v1"


def _batch_request_digest(
    request: VectorWriteBatchRequestV1,
    *,
    point_write_digests: tuple[str, ...],
) -> str:
    """用已经随点固定的摘要计算批次摘要，避免重复处理向量字节。"""

    if len(point_write_digests) != len(request.points):
        raise KnowledgeContractError("批次点摘要数量与点清单不一致")
    point_ids = b"".join(
        _uuid_bytes(point.evidence_unit_ref, field_name="evidence_unit_ref") for point in request.points
    )
    point_digests = b"".join(_raw_digest(value, field_name="point_write_digest") for value in point_write_digests)
    body = b"".join(
        (
            _BATCH_WRITE_ALGORITHM,
            _uuid_bytes(request.attempt.space_ref, field_name="space_ref"),
            _uuid_bytes(request.attempt.attempt_ref, field_name="attempt_ref"),
            sha256(request.attempt.collection_ref.encode("utf-8", errors="strict")).digest(),
            struct.pack("!I", len(request.points)),
            point_ids,
            point_digests,
        )
    )
    return "sha256:" + sha256(body).hexdigest()


@dataclass(frozen=True, slots=True)
class _FrozenQdrantPointV1:
    """写前固定的单点字段；每次发送时再生成独立 JSON 对象。"""

    source: BuildVectorPointV1
    dense_float32: tuple[float, ...]
    dense_bytes: bytes
    point_write_digest: str

    @property
    def point_ref(self) -> str:
        """返回 Qdrant 点标识。"""

        return self.source.evidence_unit_ref

    def payload(self) -> dict[str, object]:
        """返回严格固定字段附加数据。"""

        return {
            "material_ref": self.source.material_ref,
            "source_ref": self.source.source_ref,
            "unit_identity_digest": self.source.unit_identity_digest,
            "dense_input_digest": self.source.dense_input_digest,
            "lexical_input_digest": self.source.lexical_input_digest,
            "required_relations_digest": self.source.required_relations_digest,
            "point_write_digest": self.point_write_digest,
        }

    def wire_record(self) -> dict[str, object]:
        """返回只有固定标识、两种向量和固定字段附加数据的点对象。"""

        return {
            "id": self.point_ref,
            "vector": {
                "dense": list(self.dense_float32),
                "lexical_bm25": {
                    "text": self.source.lexical_text,
                    "model": _LEXICAL_MODEL,
                    "options": fixed_bm25_options_v1(),
                },
            },
            "payload": self.payload(),
        }


@dataclass(frozen=True, slots=True)
class _FrozenQdrantBatchV1:
    """写前固定的有序点清单和批次摘要。"""

    points: tuple[_FrozenQdrantPointV1, ...]
    batch_request_digest: str


@dataclass(frozen=True, slots=True)
class _QdrantReadbackDecisionV1:
    """显式点读取后得到的相同、缺失和不一致分组。"""

    matched_point_refs: tuple[str, ...]
    missing_point_refs: tuple[str, ...]
    mismatched_point_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _StartedWriterV1:
    """完成任务、JWT 和集合字段核对后的写会话。"""

    attempt: BuildAttemptIdentityV1
    credential: ValidatedQdrantWriterJwtV1
    collection_schema_digest: str


class QdrantBuildWriterAdapterV1:
    """只预检目标集合、强一致写点，并在结果未知时读取原点。"""

    def __init__(
        self,
        *,
        client: QdrantBuildClientPort,
        worker_start_ref: str,
        credential_loader: CredentialLoader | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """绑定具体工作器；不接收 URL、签发能力或集合管理能力。

        参数:
            client（QdrantBuildClientPort）表示提供集合预检、写点与回读操作的固定客户端。
            worker_start_ref（str）表示当前工作器启动实例的稳定引用。
            credential_loader（CredentialLoader | None）表示读取任务私有写凭据的能力；为空时使用固定路径实现。
            monotonic_ns（Callable[[], int]）表示排队、请求和对账共享的单调纳秒时钟。
            utc_now（Callable[[], datetime]）表示核对凭据有效期使用的 UTC 时钟。
        """

        if not isinstance(client, QdrantBuildClientPort):
            raise TypeError("Qdrant 写适配器需要 QdrantBuildClientPort")
        if not isinstance(worker_start_ref, str) or not worker_start_ref:
            raise TypeError("Qdrant 写适配器必须绑定当前工作器启动引用")
        if credential_loader is not None and not callable(credential_loader):
            raise TypeError("credential_loader 必须可调用")
        if not callable(monotonic_ns) or not callable(utc_now):
            raise TypeError("Qdrant 写适配器时钟必须可调用")
        self._client = client
        self._worker_start_ref = worker_start_ref
        self._credential_loader = credential_loader or _load_fixed_credential
        self._monotonic_ns = monotonic_ns
        self._utc_now = utc_now
        self._writer_lock = asyncio.Lock()
        self._started: _StartedWriterV1 | None = None

    async def write_batch(self, request: VectorWriteBatchRequestV1) -> VectorBatchWriteResultV1:
        """写固定批次；结果未知时只补写读取结果明确缺失的原点一次。

        参数:
            request（VectorWriteBatchRequestV1）表示绑定构建尝试、集合、绝对截止和有序点集的写请求。

        返回:
            VectorBatchWriteResultV1: 已确认全部点存在并记录是否发生结果未知对账的批次完成事实。
        """

        if not isinstance(request, VectorWriteBatchRequestV1):
            raise TypeError("Qdrant 构建写入必须使用 VectorWriteBatchRequestV1")
        try:
            frozen = _freeze_batch(request)
        except (KnowledgeContractError, ValueError) as error:
            raise VectorBuildIntegrityError("qdrant_point_fields_invalid") from error
        await self._acquire_with_deadline(request)
        try:
            session = await self._ensure_started(request=request)
            try:
                response = await self._client.upsert_points(
                    collection_ref=session.attempt.collection_ref,
                    points=tuple(point.wire_record() for point in frozen.points),
                    credential=session.credential,
                    timeout_seconds=self._remaining(request),
                )
                _verify_completed_upsert(response)
            except QdrantUpsertResultUnknown:
                return await self._reconcile_unknown(
                    request=request,
                    batch=frozen,
                    session=session,
                )
            except (QdrantRequestRejected, QdrantUpstreamUnavailable) as error:
                raise VectorBuildUnavailable("qdrant_upsert_rejected") from error
            except ValueError as error:
                raise VectorBuildIntegrityError("qdrant_write_request_invalid") from error
            return _vector_batch_write_result(
                request=request,
                batch=frozen,
                session=session,
                reconciliation_used=False,
                repaired_missing_count=0,
            )
        finally:
            self._writer_lock.release()

    async def copy_sealed(self, batch: SealedFileCopyBatchV1) -> tuple[str, tuple[str, ...]]:
        """核对基准的完整点，原样复制向量，并绑定本发布的引用及写入摘要。"""
        await self._acquire_with_deadline(batch)
        try:
            session = await self._ensure_started(request=batch)
            if session.credential.reuse_collection_ref != batch.base.collection_ref:
                raise VectorBuildIntegrityError("build_reuse_credential_invalid")

            async def read(collection: str, ids: tuple[str, ...]) -> dict[str, dict[str, object]]:
                response = await self._client.get_points(
                    collection_ref=collection, point_ids=ids, credential=session.credential,
                    timeout_seconds=self._remaining(batch),
                )
                records: dict[str, dict[str, object]] = {}
                result = response.value.get("result")
                if response.value.get("status") != "ok" or not isinstance(result, list):
                    raise VectorBuildIntegrityError("build_reuse_points_invalid")
                for item in result:
                    if (not isinstance(item, dict) or not isinstance(ref := item.get("id"), str)
                            or ref not in ids or ref in records):
                        raise VectorBuildIntegrityError("build_reuse_point_invalid")
                    records[ref] = {key: item[key] for key in ("id", "payload", "vector")}
                return records

            async def write(points: tuple[dict[str, object], ...]) -> None:
                response = await self._client.upsert_points(collection_ref=session.attempt.collection_ref,
                    points=points, credential=session.credential, timeout_seconds=self._remaining(batch))
                _verify_completed_upsert(response)

            source = await read(batch.base.collection_ref, tuple(p.base_point_ref for p in batch.points))
            target: dict[str, dict[str, object]] = {}
            digests: list[str] = []
            for point in batch.points:
                item = source.get(point.base_point_ref)
                if item is None:
                    raise VectorBuildIntegrityError("build_reuse_sealed_point_mismatch")
                target[point.published_ref], digest = rebind_sealed_file_point_v1(item, point)
                digests.append(digest)
            try:
                await write(tuple(target.values()))
            except QdrantUpsertResultUnknown:
                observed = await read(session.attempt.collection_ref, tuple(target))
                if any(target[ref] != record for ref, record in observed.items()):
                    raise VectorBuildIntegrityError("build_reuse_sealed_copy_mismatch") from None
                missing = tuple(record for ref, record in target.items() if ref not in observed)
                if missing:
                    try:
                        await write(missing)
                    except QdrantUpsertResultUnknown as error:
                        raise VectorBuildResultUnknown("qdrant_result_unknown_second_upsert_unknown") from error
            return session.collection_schema_digest, tuple(digests)
        except (KeyError, ValueError, KnowledgeContractError) as error:
            raise VectorBuildIntegrityError("build_reuse_sealed_point_invalid") from error
        except (QdrantRequestRejected, QdrantUpstreamUnavailable) as error:
            raise VectorBuildUnavailable("build_reuse_sealed_copy_unavailable") from error
        finally:
            self._writer_lock.release()

    async def _ensure_started(self, *, request: VectorWriteBatchRequestV1 | SealedFileCopyBatchV1) -> _StartedWriterV1:
        """核对数据库任务、JWT、硬截止和目标集合固定字段后建立会话。"""

        now = self._require_live_attempt_time(request.attempt)
        if request.attempt.worker_start_ref != self._worker_start_ref:
            raise VectorBuildIntegrityError("qdrant_writer_start_identity_mismatch")
        started = self._started
        if started is not None:
            if started.attempt != request.attempt:
                raise VectorBuildIntegrityError("qdrant_writer_attempt_reuse_forbidden")
            if int(now.timestamp()) >= started.credential.expires_at_unix:
                raise VectorBuildUnavailable("qdrant_writer_credential_expired")
            return started
        try:
            credential = self._credential_loader(request.attempt)
        except QdrantCredentialError as error:
            raise VectorBuildUnavailable("qdrant_writer_credential_unavailable") from error
        _verify_credential_binding(request.attempt, credential)
        if int(now.timestamp()) >= credential.expires_at_unix:
            raise VectorBuildUnavailable("qdrant_writer_credential_expired")
        try:
            collection_response = await self._client.get_collection(
                collection_ref=request.attempt.collection_ref,
                credential=credential,
                timeout_seconds=self._remaining(request),
            )
            schema_digest = _verify_collection(collection_response)
        except (QdrantRequestRejected, QdrantUpstreamUnavailable) as error:
            raise VectorBuildUnavailable("qdrant_collection_preflight_unavailable") from error
        except (KnowledgeContractError, ValueError) as error:
            raise VectorBuildIntegrityError("qdrant_collection_schema_mismatch") from error
        session = _StartedWriterV1(
            attempt=request.attempt,
            credential=credential,
            collection_schema_digest=schema_digest,
        )
        self._started = session
        return session

    async def _reconcile_unknown(
        self,
        *,
        request: VectorWriteBatchRequestV1,
        batch: _FrozenQdrantBatchV1,
        session: _StartedWriterV1,
    ) -> VectorBatchWriteResultV1:
        """读取全部原点；不一致立即失败，只补写明确缺失的原点。"""

        point_refs = tuple(point.point_ref for point in batch.points)
        try:
            response = await self._client.get_points(
                collection_ref=session.attempt.collection_ref,
                point_ids=point_refs,
                credential=session.credential,
                timeout_seconds=self._remaining(request),
            )
            decision = _classify_readback(batch=batch, response=response)
        except (
            QdrantRequestRejected,
            QdrantUpstreamUnavailable,
            VectorBuildUnavailable,
        ) as error:
            raise VectorBuildResultUnknown("qdrant_result_unknown_readback_failed") from error
        except (KnowledgeContractError, ValueError) as error:
            raise VectorBuildIntegrityError("qdrant_result_unknown_readback_invalid") from error
        if decision.mismatched_point_refs:
            raise VectorBuildIntegrityError("qdrant_result_unknown_point_mismatch")
        missing = frozenset(decision.missing_point_refs)
        if not missing:
            return _vector_batch_write_result(
                request=request,
                batch=batch,
                session=session,
                reconciliation_used=True,
                repaired_missing_count=0,
            )
        missing_points = tuple(point for point in batch.points if point.point_ref in missing)
        try:
            response = await self._client.upsert_points(
                collection_ref=session.attempt.collection_ref,
                points=tuple(point.wire_record() for point in missing_points),
                credential=session.credential,
                timeout_seconds=self._remaining(request),
            )
            _verify_completed_upsert(response)
        except QdrantUpsertResultUnknown as error:
            raise VectorBuildResultUnknown("qdrant_result_unknown_second_upsert_unknown") from error
        except (QdrantRequestRejected, QdrantUpstreamUnavailable) as error:
            raise VectorBuildUnavailable("qdrant_missing_point_repair_rejected") from error
        except ValueError as error:
            raise VectorBuildIntegrityError("qdrant_missing_point_repair_invalid") from error
        return _vector_batch_write_result(
            request=request,
            batch=batch,
            session=session,
            reconciliation_used=True,
            repaired_missing_count=len(missing_points),
        )

    async def _acquire_with_deadline(self, request: VectorWriteBatchRequestV1 | SealedFileCopyBatchV1) -> None:
        """把等待同一工作器串行写点的时间计入原绝对截止。"""

        try:
            async with asyncio.timeout(self._remaining(request)):
                await self._writer_lock.acquire()
        except TimeoutError as error:
            raise VectorBuildUnavailable("qdrant_writer_queue_deadline_exceeded") from error

    def _remaining(self, request: VectorWriteBatchRequestV1 | SealedFileCopyBatchV1) -> float:
        """每次排队与外部调用同时受原单调截止和数据库任务硬截止约束。"""

        remaining = request.deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
        now = self._require_live_attempt_time(request.attempt)
        return min(remaining, (request.attempt.execution_expires_at - now).total_seconds())

    def _require_live_attempt_time(self, attempt: BuildAttemptIdentityV1) -> datetime:
        """复用唯一 UTC 窗口判定，避免耗时预检或对账后继续使用旧的期限结论。"""

        now = self._utc_now()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise VectorBuildUnavailable("qdrant_writer_clock_unavailable")
        now = now.astimezone(UTC)
        if not attempt.started_at <= now < attempt.execution_expires_at:
            raise VectorBuildUnavailable("qdrant_build_attempt_expired")
        return now


def _freeze_batch(request: VectorWriteBatchRequestV1) -> _FrozenQdrantBatchV1:
    """把领域点转换成可重复生成相同线格式的固定批次。"""

    points: list[_FrozenQdrantPointV1] = []
    for source in request.points:
        if source.dense_vector.dimension != installed_embedding_profile_v1().dimension:
            raise VectorBuildIntegrityError("qdrant_embedding_dimension_mismatch")
        dense_values, dense_bytes = _float32_values_and_bytes(source.dense_vector)
        points.append(
            _FrozenQdrantPointV1(
                source=source,
                dense_float32=dense_values,
                dense_bytes=dense_bytes,
                point_write_digest=_point_write_digest(source, dense_bytes=dense_bytes),
            )
        )
    frozen_points = tuple(points)
    batch_digest = _batch_request_digest(
        request,
        point_write_digests=tuple(point.point_write_digest for point in frozen_points),
    )
    return _FrozenQdrantBatchV1(
        points=frozen_points,
        batch_request_digest=batch_digest,
    )


def _verify_collection(response: QdrantJsonObjectV1) -> str:
    """提取并核对固定集合字段；计数和运行时附加字段不进入摘要。"""

    observed = read_collection_schema_v1(response.value)
    if observed != expected_collection_schema_v1():
        raise ValueError("Qdrant 集合模式不符合批准配置")
    canonical = canonical_json_bytes_v1(observed)
    return "sha256:" + sha256(canonical).hexdigest()


def _verify_completed_upsert(response: QdrantJsonObjectV1) -> None:
    """只有 Qdrant 明确返回 completed 才确认本次强一致写入。"""

    try:
        root = _object(response.value, field_name="upsert_response")
        result = _object(root.get("result"), field_name="upsert_response.result")
    except ValueError:
        raise QdrantUpsertResultUnknown("upsert_response_incomplete") from None
    if root.get("status") != "ok" or result.get("status") != "completed":
        raise QdrantUpsertResultUnknown("upsert_response_not_completed")


def _classify_readback(
    *,
    batch: _FrozenQdrantBatchV1,
    response: QdrantJsonObjectV1,
) -> _QdrantReadbackDecisionV1:
    """逐点核对原标识、固定字段、稠密向量与有限稀疏向量。"""

    root = _object(response.value, field_name="readback_response")
    if root.get("status") != "ok" or type(root.get("status")) is not str:
        raise ValueError("Qdrant 点读取状态不是 ok")
    result = _array(root.get("result"), field_name="readback_response.result")
    expected = {point.point_ref: point for point in batch.points}
    returned: dict[str, Mapping[str, object]] = {}
    for index, raw_point in enumerate(result):
        point = _object(raw_point, field_name=f"readback_response.result[{index}]")
        point_ref = point.get("id")
        if not isinstance(point_ref, str) or point_ref not in expected or point_ref in returned:
            raise ValueError("Qdrant 点读取包含未知、非法或重复标识")
        returned[point_ref] = point
    matched: list[str] = []
    missing: list[str] = []
    mismatched: list[str] = []
    for point_ref, frozen in expected.items():
        actual = returned.get(point_ref)
        if actual is None:
            missing.append(point_ref)
        elif _readback_point_matches(frozen=frozen, actual=actual):
            matched.append(point_ref)
        else:
            mismatched.append(point_ref)
    return _QdrantReadbackDecisionV1(
        matched_point_refs=tuple(matched),
        missing_point_refs=tuple(missing),
        mismatched_point_refs=tuple(mismatched),
    )


def _readback_point_matches(
    *,
    frozen: _FrozenQdrantPointV1,
    actual: Mapping[str, object],
) -> bool:
    """返回一个已存在点是否逐项等于原固定点。"""

    payload = actual.get("payload")
    vectors = actual.get("vector")
    if not isinstance(payload, dict) or set(payload) != _PAYLOAD_FIELDS or payload != frozen.payload():
        return False
    if not isinstance(vectors, dict) or set(vectors) != _VECTOR_FIELDS:
        return False
    try:
        actual_dense_bytes = _finite_float32_bytes(
            vectors.get("dense"),
            field_name="readback.vector.dense",
            expected_length=frozen.source.dense_vector.dimension,
        )
    except (KnowledgeContractError, ValueError, struct.error):
        return False
    if actual_dense_bytes != frozen.dense_bytes:
        return False
    try:
        _require_sparse_vector_v1(vectors.get("lexical_bm25"))
    except ValueError:
        return False
    return True


def _array(value: object, *, field_name: str) -> Sequence[object]:
    """要求响应节点是 JSON 数组。"""

    if not isinstance(value, list):
        raise ValueError(f"{field_name} 必须为 JSON 数组")
    return tuple(value)


def _load_fixed_credential(attempt: BuildAttemptIdentityV1) -> ValidatedQdrantWriterJwtV1:
    """从固定容器 Secret 路径加载并绑定本次数据库任务身份。"""

    return load_fixed_qdrant_writer_jwt_v1(
        attempt_ref=attempt.attempt_ref,
        collection_ref=attempt.collection_ref,
        writer_credential_ref=attempt.writer_credential_ref,
        credential_collection_ref=attempt.credential_collection_ref,
        credential_expires_at=attempt.credential_expires_at,
    )


def _verify_credential_binding(
    attempt: BuildAttemptIdentityV1,
    credential: ValidatedQdrantWriterJwtV1,
) -> None:
    """启动时逐字段核对 JWT 非秘密绑定，拒绝旧任务或额外集合凭据。"""

    if not isinstance(credential, ValidatedQdrantWriterJwtV1):
        raise VectorBuildIntegrityError("qdrant_writer_credential_type_invalid")
    expected_exp = int(attempt.credential_expires_at.timestamp()) - 30
    if (
        credential.attempt_ref != attempt.attempt_ref
        or credential.collection_ref != attempt.collection_ref
        or credential.writer_credential_ref != attempt.writer_credential_ref
        or credential.credential_collection_ref != attempt.credential_collection_ref
        or credential.expires_at_unix != expected_exp
    ):
        raise VectorBuildIntegrityError("qdrant_writer_credential_binding_mismatch")


def _vector_batch_write_result(
    *,
    request: VectorWriteBatchRequestV1,
    batch: _FrozenQdrantBatchV1,
    session: _StartedWriterV1,
    reconciliation_used: bool,
    repaired_missing_count: int,
) -> VectorBatchWriteResultV1:
    """形成批次级向量写入结果，不冒充撤权后的正式集合清单。"""

    return VectorBatchWriteResultV1(
        attempt_ref=request.attempt.attempt_ref,
        collection_ref=request.attempt.collection_ref,
        point_refs=tuple(point.point_ref for point in batch.points),
        collection_schema_digest=session.collection_schema_digest,
        batch_request_digest=batch.batch_request_digest,
        point_write_digests=tuple(point.point_write_digest for point in batch.points),
        reconciliation_used=reconciliation_used,
        repaired_missing_count=repaired_missing_count,
    )
