"""TEI 单输入与 Qdrant 构建写入的窄协议边界测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx2
import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.query_request import (
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.adapters.build.qdrant_build_writer import QdrantBuildWriterAdapterV1
from knowledge_base.adapters.qdrant import query as qdrant_query
from knowledge_base.adapters.qdrant.client import FixedQdrantBuildClientV1
from knowledge_base.adapters.qdrant.point_protocol import (
    qdrant_observed_point_write_digest_v1,
    qdrant_point_write_digest_v1,
)
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
    QdrantJsonObjectV1,
    QdrantUpsertResultUnknown,
    QdrantUpstreamUnavailable,
    ValidatedQdrantWriterJwtV1,
    consume_qdrant_writer_jwt_handoff_v1,
    qdrant_build_access_v1,
)
from knowledge_base.adapters.query.document_embedding import DocumentEmbeddingAdapterV1
from knowledge_base.adapters.tei import client as tei_client
from knowledge_base.adapters.tei.client import (
    FixedTeiEmbeddingClientV1,
)
from knowledge_base.domain.build.vector_build import (
    AbsoluteBuildDeadlineV1,
    BuildAttemptIdentityV1,
    BuildVectorPointV1,
    DenseVectorV1,
    DocumentEmbeddingBatchV1,
    DocumentEmbeddingInputV1,
    VectorBuildIntegrityError,
    VectorBuildResultUnknown,
    VectorBuildUnavailable,
    VectorWriteBatchRequestV1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.embedding import (
    EmbeddingRateLimited,
    EmbeddingResponseV1,
    EmbeddingUpstreamUnavailable,
)

_UUID7_TIMESTAMP = 0x0198F0A12345
_STARTED_AT = datetime(2026, 8, 30, 0, 0, tzinfo=UTC)
_NOW = _STARTED_AT + timedelta(hours=1)
_DEADLINE = AbsoluteBuildDeadlineV1(monotonic_deadline_ns=60_000_000_000)
_SERVICE_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
_VECTOR = (2.0**-0.5, 2.0**-0.5) + (0.0,) * 1022
_LEXICAL_CONFIG_CANONICAL = (
    b'{"model":"qdrant/bm25","options":{"ascii_folding":false,'
    b'"avg_len":256,"b":0.75,"k":1.2,"language":null,"lowercase":true,'
    b'"max_token_len":null,"min_token_len":null,"stemmer":{"language":"english","type":"snowball"},'
    b'"stopwords":{"custom":[],"languages":[]},"tokenizer":"multilingual"}}'
)
_SCHEMA_FIELDS: Mapping[str, object] = {
    "vectors": {"dense": {"size": 1024, "distance": "Cosine", "datatype": "float32"}},
    "sparse_vectors": {"lexical_bm25": {"modifier": "idf"}},
    "hnsw_config": {"m": 16, "ef_construct": 100, "full_scan_threshold": 10000},
    "quantization_config": None,
    "payload_schema": {"material_ref": {"data_type": "keyword"}, "source_ref": {"data_type": "keyword"}},
}
_SCHEMA_DIGEST = "sha256:" + sha256(canonical_json_bytes_v1(_SCHEMA_FIELDS)).hexdigest()
_UPSERT_COMPLETED = QdrantJsonObjectV1({"status": "ok", "result": {"operation_id": 7, "status": "completed"}})


def _uuid7(sequence: int) -> str:
    """生成按 UUID 字节升序的稳定 UUIDv7 测试身份。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _digest(value: bytes) -> str:
    """返回测试对象使用的带算法 SHA-256。"""

    return "sha256:" + sha256(value).hexdigest()


def _raw_digest(value: str) -> bytes:
    """把测试摘要转换为 32 字节。"""

    return bytes.fromhex(value.removeprefix("sha256:"))


def _embedding_input(sequence: int) -> DocumentEmbeddingInputV1:
    """建立无查询前缀的文档输入。"""

    text = f"测试证据正文 {sequence}"
    return DocumentEmbeddingInputV1(
        evidence_unit_ref=_uuid7(100 + sequence),
        text=text,
        dense_input_digest=_digest(text.encode("utf-8")),
    )


def _attempt(*, sequence: int = 1) -> BuildAttemptIdentityV1:
    """建立已经由数据库领取的一次构建任务身份。"""

    space_ref = _uuid7(1)
    attempt_ref = _uuid7(10 + sequence)
    return BuildAttemptIdentityV1(
        space_ref=space_ref,
        attempt_ref=attempt_ref,
        collection_ref=f"kb_{space_ref.replace('-', '')}_{attempt_ref.replace('-', '')}",
        writer_credential_ref=_uuid7(20 + sequence),
        started_at=_STARTED_AT,
        credential_expires_at=_STARTED_AT + timedelta(hours=24),
        worker_start_ref=_uuid7(30 + sequence),
        state="running",
    )


def _high_precision_vector() -> tuple[float, ...]:
    """生成包含长 JSON 数字文本、但仍通过 L2 核对的固定 float32 向量。"""

    raw = tuple(math.sin(index + 1) * ((index % 31) + 1) for index in range(1024))
    norm = math.sqrt(math.fsum(value * value for value in raw))
    return tuple(struct.unpack("!f", struct.pack("!f", value / norm))[0] for value in raw)


def _vector_point(
    sequence: int,
    *,
    dense_values: tuple[float, ...] = _VECTOR,
    lexical_text: str | None = None,
) -> BuildVectorPointV1:
    """建立供应商中立的向量写入输入。"""

    active_text = lexical_text if lexical_text is not None else f"词法正文 {sequence}"
    return BuildVectorPointV1(
        evidence_unit_ref=_uuid7(100 + sequence),
        material_ref=_uuid7(200 + sequence),
        unit_identity_digest=_digest(f"unit-{sequence}".encode()),
        dense_vector=DenseVectorV1(values=dense_values, dimension=1024),
        dense_input_digest=_digest(f"dense-{sequence}".encode()),
        lexical_text=active_text,
        lexical_input_digest=_digest(active_text.encode("utf-8")),
        required_relations_digest=_digest(f"relations-{sequence}".encode()), source_ref=_uuid7(300 + sequence),
    )


def _write_request(
    *,
    count: int = 2,
    attempt: BuildAttemptIdentityV1 | None = None,
) -> VectorWriteBatchRequestV1:
    """建立按稳定点 UUID 字节升序的写入批次。"""

    return VectorWriteBatchRequestV1(
        attempt=attempt or _attempt(),
        points=tuple(_vector_point(sequence) for sequence in range(1, count + 1)),
        deadline=_DEADLINE,
    )


def _jwt_bytes(
    attempt: BuildAttemptIdentityV1,
    *,
    access: object | None = None,
    extra_claims: dict[str, object] | None = None,
) -> bytearray:
    """形成仅用于结构校验测试、不是正式签发物的 JWT 字节。"""

    header = {"alg": "HS256", "typ": "JWT"}
    claims: dict[str, object] = {
        "access": ([{"access": "rw", "collection": attempt.collection_ref}] if access is None else access),
        "exp": int(attempt.credential_expires_at.timestamp()) - 30,
        "sub": attempt.attempt_ref,
        "value_exists": {
            "collection": attempt.credential_collection_ref,
            "matches": [
                {"key": "credential_ref", "value": attempt.writer_credential_ref},
                {"key": "attempt_ref", "value": attempt.attempt_ref},
                {"key": "state", "value": "active"},
            ],
        },
    }
    claims.update(extra_claims or {})

    def encode(value: object) -> str:
        raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    signature = base64.urlsafe_b64encode(b"unit-signature-is-not-a-real-key!!"[:32]).rstrip(b"=").decode()
    return bytearray(f"{encode(header)}.{encode(claims)}.{signature}".encode())


def _credential(attempt: BuildAttemptIdentityV1) -> ValidatedQdrantWriterJwtV1:
    """消费测试 JWT，并经过与生产相同的声明核对入口。"""

    return consume_qdrant_writer_jwt_handoff_v1(
        _jwt_bytes(attempt),
        attempt_ref=attempt.attempt_ref,
        collection_ref=attempt.collection_ref,
        writer_credential_ref=attempt.writer_credential_ref,
        credential_collection_ref=attempt.credential_collection_ref,
        credential_expires_at=attempt.credential_expires_at,
    )


def _collection_document(*, missing_size: bool = False) -> dict[str, object]:
    """返回带动态字段的 Qdrant 1.19 集合响应单元协议样本。"""

    dense: dict[str, object] = {
        "size": 1024,
        "distance": "Cosine",
        "datatype": "float32",
        "on_disk": False,
    }
    if missing_size:
        del dense["size"]
    return {
        "status": "ok",
        "result": {
            "status": "green",
            "optimizer_status": "ok",
            "points_count": 321,
            "config": {
                "params": {
                    "vectors": {"dense": dense},
                    "sparse_vectors": {"lexical_bm25": {"modifier": "idf", "index": {"on_disk": False}}},
                    "shard_number": 1,
                },
                "hnsw_config": {
                    "m": 16,
                    "ef_construct": 100,
                    "full_scan_threshold": 10000,
                    "max_indexing_threads": 0,
                },
                "quantization_config": None,
                "optimizer_config": {"deleted_threshold": 0.2},
            },
            "payload_schema": {"material_ref": {"data_type": "keyword", "points": 321},
                               "source_ref": {"data_type": "keyword", "points": 321}},
        },
        "time": 0.0003,
    }


def _mapping(value: object) -> Mapping[str, object]:
    """把单元协议样本中的已知对象收窄为映射。"""

    assert isinstance(value, dict)
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    return cast(Mapping[str, object], value)


def _readback_record(record: Mapping[str, object], *, mode: str) -> dict[str, object] | None:
    """从首次写点构造 Qdrant get_points 形状；只用于协议单元替身。"""

    if mode == "missing":
        return None
    payload = dict(_mapping(record["payload"]))
    source_vectors = _mapping(record["vector"])
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    dense = list(cast(list[object], source_vectors["dense"]))
    sparse: dict[str, object] = {"indices": [2, 11], "values": [0.25, 1.5]}
    if mode == "payload_mismatch":
        payload["dense_input_digest"] = _digest(b"different")
    elif mode == "dense_mismatch":
        dense[0] = 0.0
    elif mode == "sparse_invalid":
        sparse = {"indices": [11, 2], "values": [0.25, 1.5]}
    elif mode == "sparse_too_many":
        sparse = {"indices": list(range(513)), "values": [0.25] * 513}
    elif mode == "sparse_empty":
        sparse = {"indices": [], "values": []}
    elif mode == "sparse_length_mismatch":
        sparse = {"indices": [], "values": [0.25]}
    elif mode != "matched":
        raise AssertionError(f"unknown unit readback mode: {mode}")
    return {
        "id": record["id"],
        "payload": payload,
        "vector": {"dense": dense, "lexical_bm25": sparse},
    }


class _UnitTeiClient:
    """仅验证适配器顺序和错误决策的单元协议替身。"""

    def __init__(self, *, failure_at: int | None = None) -> None:
        self.calls: list[str] = []
        self.timeouts: list[float] = []
        self.failure_at = failure_at
        self.active = 0
        self.maximum_active = 0

    async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
        assert timeout_seconds > 0
        self.timeouts.append(timeout_seconds)
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        try:
            self.calls.append(text)
            if self.failure_at == len(self.calls):
                raise EmbeddingRateLimited("http_429")
            await asyncio.sleep(0)
            return EmbeddingResponseV1(vector=_VECTOR)
        finally:
            self.active -= 1


class _UnitQdrantClient:
    """只记录三个允许操作的协议单元替身，不模拟服务端业务。"""

    def __init__(
        self,
        *,
        upsert_outcomes: list[QdrantJsonObjectV1 | BaseException] | None = None,
        readback_modes: Mapping[str, str] | None = None,
        missing_schema_size: bool = False,
    ) -> None:
        self.actions: list[str] = []
        self.timeouts: list[float] = []
        self.upsert_batches: list[tuple[dict[str, object], ...]] = []
        self.upsert_outcomes = list(upsert_outcomes or [_UPSERT_COMPLETED])
        self.readback_modes = dict(readback_modes or {})
        self.missing_schema_size = missing_schema_size

    async def get_collection(
        self,
        *,
        collection_ref: str,
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        assert credential.collection_ref == collection_ref
        assert timeout_seconds > 0
        self.timeouts.append(timeout_seconds)
        self.actions.append("get_collection")
        return QdrantJsonObjectV1(_collection_document(missing_size=self.missing_schema_size))

    async def upsert_points(
        self,
        *,
        collection_ref: str,
        points: tuple[dict[str, object], ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        assert credential.collection_ref == collection_ref
        assert timeout_seconds > 0
        self.timeouts.append(timeout_seconds)
        self.actions.append("upsert_points")
        self.upsert_batches.append(points)
        outcome = self.upsert_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def get_points(
        self,
        *,
        collection_ref: str,
        point_ids: tuple[str, ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        assert credential.collection_ref == collection_ref
        assert timeout_seconds > 0
        self.timeouts.append(timeout_seconds)
        self.actions.append("get_points")
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        first_batch = {cast(str, point["id"]): point for point in self.upsert_batches[0]}
        records: list[object] = []
        for point_ref in point_ids:
            mode = self.readback_modes.get(point_ref, "matched")
            record = _readback_record(first_batch[point_ref], mode=mode)
            if record is not None:
                records.append(record)
        return QdrantJsonObjectV1({"status": "ok", "result": records, "time": 0.0002})


@pytest.mark.parametrize("duplicate_key", (False, True))
def test_read_only_query_consumes_embedding_port_and_shared_json_boundary(
    monkeypatch: pytest.MonkeyPatch, duplicate_key: bool,
) -> None:
    """查询只发出两个只读通道请求，共用 JSON 拒绝不能因拆除写客户端依赖而失效。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅替换固定时钟和凭据读取的作用域。
        duplicate_key（bool）表示是否注入真实响应字节中的重复 JSON 键。
    """
    plan = KnowledgeQueryPlan(
        request_digest=_digest(b"query-request"),
        query_text="公开设备资料",
        knowledge_scope=KnowledgeScopeV1(
            KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
        ),
        user_access_snapshot_digest=_digest(b"query-access"),
        space_ref=_uuid7(1),
        access_revision=1,
        route=KnowledgeQueryRoute.HYBRID,
        identifier_values=(),
        effective_time=_NOW,
        knowledge_version_ref=_uuid7(2),
        freshness_snapshot_ref=_uuid7(3),
        budgets=KnowledgeQueryBudgetsV1(),
        deadline_boottime_ns=3_000_000_000,
    )
    requests: list[httpx2.Request] = []
    embedding_inputs: list[str] = []

    class Embedding:
        """只实现无连接的单文本端口，不继承或创建 TEI HTTP 客户端。"""
        async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
            embedding_inputs.append(text)
            # 这里核对共享检索预算，向量库 HTTP 请求另受一秒的单次时限约束。
            assert timeout_seconds == min(
                (plan.deadline_boottime_ns - 1) / 1_000_000_000, plan.budgets.retrieval_milliseconds / 1000,
            )
            return EmbeddingResponseV1(_VECTOR)

    def read_credential(path: Path) -> bytes:
        assert path == Path("/run/secrets/qdrant_read_only_api_key")
        return b"unit-test-read-only"

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        body = b'{"status":"ok","result":{"points":[]}}'
        if duplicate_key:
            body = b'{"status":"ok","status":"ok","result":{"points":[]}}'
        return httpx2.Response(200, content=body, headers={"Content-Type": "application/json"})

    monkeypatch.setattr(qdrant_query, "read_stable_secret", read_credential)
    monkeypatch.setattr(qdrant_query, "time", SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime_ns=lambda _clock: 1))

    async def run() -> None:
        client = qdrant_query.FixedQdrantKnowledgeQueryV1(
            endpoints=_SERVICE_ENDPOINTS, embedding=Embedding(), transport=httpx2.MockTransport(respond),
        )
        try:
            if duplicate_key:
                with pytest.raises(KnowledgeQueryFailure) as failure:
                    await client.retrieve(plan, collection_ref=_attempt().collection_ref)
                assert failure.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
            else:
                channels = await client.retrieve(plan, collection_ref=_attempt().collection_ref)
                assert channels.lexical == channels.dense == ()
        finally:
            await client.aclose()

    asyncio.run(run())
    assert len(requests) == 2
    assert len(embedding_inputs) == 1 and embedding_inputs[0].endswith(plan.query_text)
    assert {json.loads(request.content)["using"] for request in requests} == {"dense", "lexical_bm25"}
    for request in requests:
        assert request.method == "POST" and request.url.path.endswith("/points/query")
        assert set(request.extensions["timeout"].values()) == {1.0}
        assert request.headers["api-key"] == "unit-test-read-only" and "Authorization" not in request.headers
        assert json.loads(request.content)["with_vector"] is False
        body = json.loads(request.content)
        if body["using"] == "lexical_bm25":
            assert body["query"] == {"text": plan.query_text, **json.loads(_LEXICAL_CONFIG_CANONICAL)}


def test_tei_adapter_sends_each_logical_batch_item_once_in_stable_serial_order() -> None:
    """十六项逻辑批拆成逐项单输入，并保持严格串行。"""

    client = _UnitTeiClient()
    adapter = DocumentEmbeddingAdapterV1(client=client, monotonic_ns=lambda: 0)
    items = tuple(_embedding_input(sequence) for sequence in range(1, 17))
    results = asyncio.run(adapter.embed_documents(DocumentEmbeddingBatchV1(items=items, deadline=_DEADLINE)))
    assert client.calls == [item.text for item in items]
    assert client.maximum_active == 1
    assert tuple(result.evidence_unit_ref for result in results) == tuple(item.evidence_unit_ref for item in items)


def test_tei_adapter_does_not_retry_429_or_return_partial_results() -> None:
    """第二项 429 时整体失败，第三项不发送，也没有部分结果出口。"""

    client = _UnitTeiClient(failure_at=2)
    adapter = DocumentEmbeddingAdapterV1(client=client, monotonic_ns=lambda: 0)
    items = tuple(_embedding_input(sequence) for sequence in range(1, 4))
    with pytest.raises(VectorBuildUnavailable, match="embedding_rate_limited_no_retry"):
        asyncio.run(adapter.embed_documents(DocumentEmbeddingBatchV1(items=items, deadline=_DEADLINE)))
    assert client.calls == [items[0].text, items[1].text]


def test_tei_adapter_uses_one_absolute_deadline_across_single_requests() -> None:
    """后一个单输入只取得原截止的剩余时间。"""

    clock_values = iter((0, 10_000_000_000, 20_000_000_000))
    client = _UnitTeiClient()
    adapter = DocumentEmbeddingAdapterV1(
        client=client,
        monotonic_ns=lambda: next(clock_values),
    )
    batch = DocumentEmbeddingBatchV1(
        items=(_embedding_input(1), _embedding_input(2)),
        deadline=AbsoluteBuildDeadlineV1(monotonic_deadline_ns=30_000_000_000),
    )
    asyncio.run(adapter.embed_documents(batch))
    assert client.timeouts == [20.0, 10.0]


def test_tei_adapter_rejects_non_normalized_vector() -> None:
    """供应商返回未归一化向量时不能进入应用 DTO。"""

    class InvalidVectorClient(_UnitTeiClient):
        async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
            del text, timeout_seconds
            return EmbeddingResponseV1(vector=(2.0,) + (0.0,) * 1023)

    adapter = DocumentEmbeddingAdapterV1(
        client=InvalidVectorClient(),
        monotonic_ns=lambda: 0,
    )
    with pytest.raises(VectorBuildIntegrityError, match="embedding_vector_identity_mismatch"):
        asyncio.run(adapter.embed_documents(DocumentEmbeddingBatchV1(items=(_embedding_input(1),), deadline=_DEADLINE)))


def test_fixed_tei_client_uses_only_locked_single_input_request() -> None:
    """HTTP 边界固定内部 IP、Host、路径和五个请求字段。"""

    observed: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        observed.append(request)
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            json=[list(_VECTOR)],
        )

    async def scenario() -> EmbeddingResponseV1:
        client = FixedTeiEmbeddingClientV1(
            endpoints=_SERVICE_ENDPOINTS,
            transport=httpx2.MockTransport(handler),
        )
        try:
            return await client.embed_single("固定正文", timeout_seconds=2.0)
        finally:
            await client.aclose()

    response = asyncio.run(scenario())
    request = observed[0]
    assert str(request.url) == "http://172.30.2.30/embed"
    assert request.headers["Host"] == "kb-tei"
    assert json.loads(request.content) == {
        "dimensions": None,
        "inputs": "固定正文",
        "normalize": True,
        "prompt_name": None,
        "truncate": False,
    }
    assert response.vector == _VECTOR


@pytest.mark.parametrize(
    "access,extra_claims",
    [
        ([], None),
        ([{"access": "rw", "collection": "extra"}], None),
        (None, {"admin": True}),
    ],
)
def test_qdrant_jwt_rejects_missing_or_additional_permissions(
    access: object,
    extra_claims: dict[str, object] | None,
) -> None:
    """缺少单集合 access、换集合或附加声明都不能进入启动预检。"""

    attempt = _attempt()
    raw = _jwt_bytes(attempt, access=access, extra_claims=extra_claims)
    with pytest.raises(QdrantCredentialError):
        consume_qdrant_writer_jwt_handoff_v1(
            raw,
            attempt_ref=attempt.attempt_ref,
            collection_ref=attempt.collection_ref,
            writer_credential_ref=attempt.writer_credential_ref,
            credential_collection_ref=attempt.credential_collection_ref,
            credential_expires_at=attempt.credential_expires_at,
        )
    assert raw == b"\x00" * len(raw)


def test_qdrant_jwt_handoff_is_zeroed_and_token_is_not_represented() -> None:
    """令牌移交给调用方后覆盖原缓冲区，凭据 repr 不含令牌。"""

    attempt = _attempt()
    raw = _jwt_bytes(attempt)
    token_text = bytes(raw).decode()
    credential = _credential(attempt)
    consume_raw = _jwt_bytes(attempt)
    consumed = consume_qdrant_writer_jwt_handoff_v1(
        consume_raw,
        attempt_ref=attempt.attempt_ref,
        collection_ref=attempt.collection_ref,
        writer_credential_ref=attempt.writer_credential_ref,
        credential_collection_ref=attempt.credential_collection_ref,
        credential_expires_at=attempt.credential_expires_at,
    )
    assert consume_raw == b"\x00" * len(consume_raw)
    assert token_text not in repr(credential)
    assert consumed.expires_at_unix == int(attempt.credential_expires_at.timestamp()) - 30


@pytest.mark.parametrize(("vector_change", "sparse"), (
    (None, {"indices": [1], "values": [1.0]}),
    (None, {"indices": [], "values": []}),
    ("digest_mismatch", {"indices": [1], "values": [1.0]}),
    ("digest_mismatch", {"indices": [], "values": []}),
    ("oversized_integer", {"indices": [], "values": []}),
))
def test_independent_inventory_recomputes_actual_dense_vector(
    vector_change: str | None, sparse: dict[str, object],
) -> None:
    """独立回读拒绝摘要不符和非法数值，合法 float32 与写入算法一致。"""
    point = _vector_point(1)
    expected = qdrant_point_write_digest_v1(point)
    dense = list(struct.unpack("!1024f", struct.pack("!1024f", *point.dense_vector.values)))
    if vector_change == "digest_mismatch":
        dense[0] = 0.0
    elif vector_change == "oversized_integer":
        dense[0] = 10**400
    observed = {
        "id": point.evidence_unit_ref,
        "payload": {
            "material_ref": point.material_ref, "source_ref": point.source_ref,
            "unit_identity_digest": point.unit_identity_digest,
            "dense_input_digest": point.dense_input_digest, "lexical_input_digest": point.lexical_input_digest,
            "required_relations_digest": point.required_relations_digest, "point_write_digest": expected,
        },
        "vector": {"dense": dense, "lexical_bm25": sparse},
    }
    if vector_change is not None:
        with pytest.raises(ValueError, match="实际向量" if vector_change == "digest_mismatch" else "float32"):
            qdrant_observed_point_write_digest_v1(observed)
    else:
        assert qdrant_observed_point_write_digest_v1(observed) == expected


def test_reuse_jwt_grants_only_frozen_base_read_and_client_rejects_base_write() -> None:
    """签发期望与交接一致，旧集合读权限不能经通用客户端转成写权限。"""
    attempt, base = _attempt(), _attempt(sequence=2)
    access = qdrant_build_access_v1(attempt.collection_ref, base.collection_ref)
    credential = consume_qdrant_writer_jwt_handoff_v1(
        _jwt_bytes(attempt, access=access), attempt_ref=attempt.attempt_ref,
        collection_ref=attempt.collection_ref, writer_credential_ref=attempt.writer_credential_ref,
        credential_collection_ref=attempt.credential_collection_ref,
        credential_expires_at=attempt.credential_expires_at, reuse_collection_ref=base.collection_ref,
    )
    assert access == [
        {"collection": attempt.collection_ref, "access": "rw"}, {"collection": base.collection_ref, "access": "r"},
    ]
    for invalid in (access[:1], access + [{"collection": _attempt(sequence=3).collection_ref, "access": "r"}],
                    [access[0], {"collection": base.collection_ref, "access": "rw"}]):
        with pytest.raises(QdrantCredentialError):
            consume_qdrant_writer_jwt_handoff_v1(
                _jwt_bytes(attempt, access=invalid), attempt_ref=attempt.attempt_ref,
                collection_ref=attempt.collection_ref, writer_credential_ref=attempt.writer_credential_ref,
                credential_collection_ref=attempt.credential_collection_ref,
                credential_expires_at=attempt.credential_expires_at, reuse_collection_ref=base.collection_ref,
            )
    calls: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(200, json={"result": [], "status": "ok"})

    async def verify() -> None:
        client = FixedQdrantBuildClientV1(endpoints=_SERVICE_ENDPOINTS, transport=httpx2.MockTransport(respond))
        try:
            await client.get_points(collection_ref=base.collection_ref, point_ids=(_uuid7(101),),
                                    credential=credential, timeout_seconds=1.0)
            with pytest.raises(QdrantCredentialError):
                await client.upsert_points(collection_ref=base.collection_ref, points=({"id": _uuid7(101)},),
                                           credential=credential, timeout_seconds=1.0)
        finally:
            await client.aclose()
    asyncio.run(verify())
    assert len(calls) == 1


def test_qdrant_point_and_batch_digests_use_network_float32_binary_segments() -> None:
    """点和批摘要严格使用固定二进制段，不依赖 JSON 浮点文本。"""

    request = _write_request(count=1)
    point = request.points[0]
    dense_bytes = struct.pack("!1024f", *point.dense_vector.values)
    expected_point = _digest(
        b"".join(
            (
                b"qdrant_evidence_point_write_v2",
                uuid.UUID(point.evidence_unit_ref).bytes,
                uuid.UUID(point.material_ref).bytes,
                uuid.UUID(point.source_ref).bytes,
                _raw_digest(point.unit_identity_digest),
                _raw_digest(point.dense_input_digest),
                _raw_digest(point.lexical_input_digest),
                _raw_digest(point.required_relations_digest),
                dense_bytes,
                sha256(_LEXICAL_CONFIG_CANONICAL).digest(),
            )
        )
    )
    expected_batch = _digest(
        b"".join(
            (
                b"qdrant_evidence_batch_write_v1",
                uuid.UUID(request.attempt.space_ref).bytes,
                uuid.UUID(request.attempt.attempt_ref).bytes,
                sha256(request.attempt.collection_ref.encode()).digest(),
                struct.pack("!I", 1),
                uuid.UUID(point.evidence_unit_ref).bytes,
                _raw_digest(expected_point),
            )
        )
    )
    write_result = asyncio.run(_writer(_UnitQdrantClient(), request.attempt).write_batch(request))
    assert qdrant_point_write_digest_v1(point) == expected_point
    assert write_result.batch_request_digest == expected_batch


def test_qdrant_schema_dynamic_fields_are_ignored_and_wire_fields_are_exact() -> None:
    """动态计数不影响集合摘要，写点只有两向量和严格七字段附加数据。"""

    request = _write_request(count=1)
    client = _UnitQdrantClient()
    write_result = asyncio.run(_writer(client, request.attempt).write_batch(request))
    wire = client.upsert_batches[0][0]
    vectors = _mapping(wire["vector"])
    lexical = _mapping(vectors["lexical_bm25"])
    payload = _mapping(wire["payload"])
    assert set(wire) == {"id", "vector", "payload"}
    assert set(vectors) == {"dense", "lexical_bm25"}
    assert set(lexical) == {"text", "model", "options"}
    assert lexical["text"] == request.points[0].lexical_text
    assert lexical["model"] == "qdrant/bm25"
    assert lexical["options"] == {
        "k": 1.2,
        "b": 0.75,
        "avg_len": 256,
        "tokenizer": "multilingual",
        "language": None,
        "lowercase": True,
        "ascii_folding": False,
        "stopwords": {"languages": [], "custom": []},
        "stemmer": {"type": "snowball", "language": "english"},
        "min_token_len": None,
        "max_token_len": None,
    }
    assert set(payload) == {
        "source_ref",
        "material_ref",
        "unit_identity_digest",
        "dense_input_digest",
        "lexical_input_digest",
        "required_relations_digest",
        "point_write_digest",
    }
    assert payload["point_write_digest"] == qdrant_point_write_digest_v1(request.points[0])
    assert write_result.collection_schema_digest == _SCHEMA_DIGEST


def test_qdrant_missing_required_schema_field_stops_before_first_write() -> None:
    """集合缺少必需字段时读取 JWT 和集合后即停止，点写入为零。"""

    request = _write_request()
    client = _UnitQdrantClient(missing_schema_size=True)
    with pytest.raises(VectorBuildIntegrityError, match="qdrant_collection_schema_mismatch"):
        asyncio.run(_writer(client, request.attempt).write_batch(request))
    assert client.actions == ["get_collection"]
    assert client.upsert_batches == []


def test_qdrant_startup_rejects_different_worker_identity_before_network() -> None:
    """数据库任务不属于当前工作器时，不读取集合或写点。"""

    request = _write_request()
    client = _UnitQdrantClient()
    writer = QdrantBuildWriterAdapterV1(
        client=client,
        worker_start_ref=_uuid7(999),
        credential_loader=lambda actual: _credential(actual),
        monotonic_ns=lambda: 0,
        utc_now=lambda: _NOW,
    )
    with pytest.raises(VectorBuildIntegrityError, match="qdrant_writer_start_identity_mismatch"):
        asyncio.run(writer.write_batch(request))
    assert client.actions == []


def test_qdrant_preflight_and_write_share_one_absolute_deadline() -> None:
    """集合预检耗时从后续写入剩余时间扣除。"""

    request = VectorWriteBatchRequestV1(
        attempt=_attempt(),
        points=(_vector_point(1),),
        deadline=AbsoluteBuildDeadlineV1(monotonic_deadline_ns=30_000_000_000),
    )
    clock_values = iter((0, 10_000_000_000, 20_000_000_000))
    client = _UnitQdrantClient()
    writer = QdrantBuildWriterAdapterV1(
        client=client,
        worker_start_ref=request.attempt.worker_start_ref,
        credential_loader=lambda actual: _credential(actual),
        monotonic_ns=lambda: next(clock_values),
        utc_now=lambda: _NOW,
    )
    asyncio.run(writer.write_batch(request))
    assert client.timeouts == [20.0, 10.0]


@pytest.mark.parametrize("mode", ("matched", "sparse_empty"))
def test_qdrant_unknown_result_all_matching_never_replays_batch(mode: str) -> None:
    """首次写结果未知但全部点一致时只读取确认，不重放任何点。"""

    request = _write_request()
    client = _UnitQdrantClient(upsert_outcomes=[QdrantUpsertResultUnknown("unit_unknown")],
                              readback_modes={point.evidence_unit_ref: mode for point in request.points})
    write_result = asyncio.run(_writer(client, request.attempt).write_batch(request))
    assert client.actions == ["get_collection", "upsert_points", "get_points"]
    assert len(client.upsert_batches) == 1
    assert write_result.reconciliation_used is True
    assert write_result.repaired_missing_count == 0


def test_qdrant_unknown_result_rewrites_only_explicit_missing_original_point() -> None:
    """读取明确缺失一个点时，只补写该原点一次。"""

    request = _write_request()
    missing_ref = request.points[1].evidence_unit_ref
    client = _UnitQdrantClient(
        upsert_outcomes=[QdrantUpsertResultUnknown("unit_unknown"), _UPSERT_COMPLETED],
        readback_modes={missing_ref: "missing"},
    )
    write_result = asyncio.run(_writer(client, request.attempt).write_batch(request))
    assert client.actions == [
        "get_collection",
        "upsert_points",
        "get_points",
        "upsert_points",
    ]
    assert client.upsert_batches[1] == (client.upsert_batches[0][1],)
    assert write_result.repaired_missing_count == 1


@pytest.mark.parametrize(
    "mode",
    ["payload_mismatch", "dense_mismatch", "sparse_invalid", "sparse_too_many", "sparse_length_mismatch"],
)
def test_qdrant_unknown_result_any_readback_mismatch_stops_without_rewrite(mode: str) -> None:
    """六字段、稠密向量或稀疏向量任一不一致都不能补写。"""

    request = _write_request()
    affected_ref = request.points[0].evidence_unit_ref
    client = _UnitQdrantClient(
        upsert_outcomes=[QdrantUpsertResultUnknown("unit_unknown")],
        readback_modes={affected_ref: mode},
    )
    with pytest.raises(VectorBuildIntegrityError, match="qdrant_result_unknown_point_mismatch"):
        asyncio.run(_writer(client, request.attempt).write_batch(request))
    assert client.actions == ["get_collection", "upsert_points", "get_points"]
    assert len(client.upsert_batches) == 1


def test_qdrant_second_unknown_result_stops_without_third_write() -> None:
    """明确缺失点的唯一补写再次未知时，不得第三次写入。"""

    request = _write_request()
    missing_ref = request.points[0].evidence_unit_ref
    client = _UnitQdrantClient(
        upsert_outcomes=[
            QdrantUpsertResultUnknown("unit_first_unknown"),
            QdrantUpsertResultUnknown("unit_second_unknown"),
        ],
        readback_modes={missing_ref: "missing"},
    )
    with pytest.raises(VectorBuildResultUnknown, match="qdrant_result_unknown_second_upsert_unknown"):
        asyncio.run(_writer(client, request.attempt).write_batch(request))
    assert client.actions == [
        "get_collection",
        "upsert_points",
        "get_points",
        "upsert_points",
    ]


def test_fixed_qdrant_client_accepts_one_maximum_high_byte_batch() -> None:
    """十六点近最坏转义正文和高精度 float32 只编码发送一次，不被旧上限误拒。"""

    attempt = _attempt()
    high_precision = _high_precision_vector()
    maximum_text = "\x00" * 262_144
    request = VectorWriteBatchRequestV1(
        attempt=attempt,
        points=tuple(
            _vector_point(
                sequence,
                dense_values=high_precision,
                lexical_text=maximum_text,
            )
            for sequence in range(1, 17)
        ),
        deadline=_DEADLINE,
    )
    observed_upsert_sizes: list[int] = []

    async def handler(http_request: httpx2.Request) -> httpx2.Response:
        if http_request.method == "GET":
            return httpx2.Response(
                200,
                headers={"Content-Type": "application/json"},
                json=_collection_document(),
            )
        observed_upsert_sizes.append(len(http_request.content))
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            json=_UPSERT_COMPLETED.value,
        )

    async def scenario() -> None:
        client = FixedQdrantBuildClientV1(
            endpoints=_SERVICE_ENDPOINTS,
            transport=httpx2.MockTransport(handler),
        )
        writer = QdrantBuildWriterAdapterV1(
            client=client,
            worker_start_ref=attempt.worker_start_ref,
            credential_loader=lambda actual: _credential(actual),
            monotonic_ns=lambda: 0,
            utc_now=lambda: _NOW,
        )
        try:
            await writer.write_batch(request)
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert len(observed_upsert_sizes) == 1
    assert 256 * 1024 < observed_upsert_sizes[0] <= 32 * 1024 * 1024


def test_fixed_qdrant_client_rejects_oversized_request_before_network() -> None:
    """编码后超过 32 MiB 的请求在打开 HTTP 流前即被拒绝。"""

    attempt = _attempt()
    credential = _credential(attempt)
    network_calls = 0

    async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal network_calls
        network_calls += 1
        raise AssertionError("超限请求不得联网")

    async def scenario() -> None:
        client = FixedQdrantBuildClientV1(
            endpoints=_SERVICE_ENDPOINTS, transport=httpx2.MockTransport(forbidden_handler)
        )
        try:
            await client.upsert_points(
                collection_ref=attempt.collection_ref,
                points=({"oversized": "\x00" * 5_600_000},),
                credential=credential,
                timeout_seconds=2.0,
            )
        finally:
            await client.aclose()

    with pytest.raises(ValueError, match="超过固定字节上限"):
        asyncio.run(scenario())
    assert network_calls == 0


def test_fixed_qdrant_client_accepts_high_precision_maximum_readback_shape() -> None:
    """十六点稠密向量和各 512 项稀疏值的合法大响应可在 2 MiB 内读取。"""

    attempt = _attempt()
    credential = _credential(attempt)
    point_ids = tuple(_uuid7(100 + index) for index in range(1, 17))
    dense = list(_high_precision_vector())
    sparse_values = [struct.unpack("!f", struct.pack("!f", math.sin(index + 1) * 1000.123))[0] for index in range(512)]
    records: list[object] = []
    for index, point_id in enumerate(point_ids, start=1):
        records.append(
            {
                "id": point_id,
                "payload": {
                    "material_ref": _uuid7(300 + index),
                    "unit_identity_digest": _digest(b"unit"),
                    "dense_input_digest": _digest(b"dense"),
                    "lexical_input_digest": _digest(b"lexical"),
                    "required_relations_digest": _digest(b"relations"),
                    "point_write_digest": _digest(b"point"),
                },
                "vector": {
                    "dense": dense,
                    "lexical_bm25": {
                        "indices": list(range(0xFFFFFFFF - 511, 0x100000000)),
                        "values": sparse_values,
                    },
                },
            }
        )
    response_body = json.dumps(
        {"status": "ok", "result": records},
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    assert 512 * 1024 < len(response_body) < 2 * 1024 * 1024

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=response_body,
        )

    async def scenario() -> QdrantJsonObjectV1:
        client = FixedQdrantBuildClientV1(
            endpoints=_SERVICE_ENDPOINTS,
            transport=httpx2.MockTransport(handler),
        )
        try:
            return await client.get_points(
                collection_ref=attempt.collection_ref,
                point_ids=point_ids,
                credential=credential,
                timeout_seconds=2.0,
            )
        finally:
            await client.aclose()

    response = asyncio.run(scenario())
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    assert len(cast(list[object], response.value["result"])) == 16


class _OversizedResponseStream(httpx2.AsyncByteStream):
    """证明客户端在超过响应字节上限后不再拉取后续块的单元流。"""

    def __init__(self) -> None:
        self.chunks_yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in (
            b'{"status":"ok","result":"',
            b"x" * (2 * 1024 * 1024),
            b'"}',
        ):
            self.chunks_yielded += 1
            yield chunk


def test_fixed_qdrant_client_stops_reading_when_readback_exceeds_two_mib() -> None:
    """点读取累计超过 2 MiB 时立即停止，第三个响应块不会被读取。"""

    attempt = _attempt()
    stream = _OversizedResponseStream()

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=stream,
        )

    async def scenario() -> None:
        client = FixedQdrantBuildClientV1(
            endpoints=_SERVICE_ENDPOINTS,
            transport=httpx2.MockTransport(handler),
        )
        try:
            await client.get_points(
                collection_ref=attempt.collection_ref,
                point_ids=(_uuid7(101),),
                credential=_credential(attempt),
                timeout_seconds=2.0,
            )
        finally:
            await client.aclose()

    with pytest.raises(QdrantUpstreamUnavailable, match="response_too_large"):
        asyncio.run(scenario())
    assert stream.chunks_yielded == 2


def test_fixed_qdrant_client_exposes_only_three_locked_operations() -> None:
    """HTTP 客户端只形成集合读取、强一致写和显式点读取请求。"""

    attempt = _attempt()
    credential = _credential(attempt)
    observed: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        observed.append(request)
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={"status": "ok"},
        )

    async def scenario() -> None:
        client = FixedQdrantBuildClientV1(
            endpoints=_SERVICE_ENDPOINTS,
            transport=httpx2.MockTransport(handler),
        )
        try:
            await client.get_collection(
                collection_ref=attempt.collection_ref,
                credential=credential,
                timeout_seconds=2.0,
            )
            await client.upsert_points(
                collection_ref=attempt.collection_ref,
                points=({"id": _uuid7(101)},),
                credential=credential,
                timeout_seconds=2.0,
            )
            await client.get_points(
                collection_ref=attempt.collection_ref,
                point_ids=(_uuid7(101),),
                credential=credential,
                timeout_seconds=2.0,
            )
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert [request.method for request in observed] == ["GET", "PUT", "POST"]
    assert observed[0].url.path == f"/collections/{attempt.collection_ref}"
    assert observed[1].url.query == b"wait=true&ordering=strong"
    assert json.loads(observed[2].content) == {
        "ids": [_uuid7(101)],
        "with_payload": [
            "material_ref", "source_ref", "unit_identity_digest", "dense_input_digest",
            "lexical_input_digest", "required_relations_digest", "point_write_digest",
        ],
        "with_vector": ["dense", "lexical_bm25"],
    }
    assert all(request.headers["Host"] == "kb-qdrant:6333" for request in observed)
def _writer(
    client: _UnitQdrantClient,
    attempt: BuildAttemptIdentityV1,
) -> QdrantBuildWriterAdapterV1:
    """用真实 JWT 校对入口建立写适配器。"""

    return QdrantBuildWriterAdapterV1(
        client=client,
        worker_start_ref=attempt.worker_start_ref,
        credential_loader=lambda actual: _credential(actual),
        monotonic_ns=lambda: 0,
        utc_now=lambda: _NOW,
    )


_TEI_INVALID_RESPONSE_CASES: tuple[tuple[bytes, str], ...] = (
    (b"[[" + b"9" * 400 + b"]]", "vector_value_invalid"),
    (b"[[-" + b"9" * 400 + b"]]", "vector_value_invalid"),
    (b"[[NaN]]", "response_json_invalid"),
    (b"[[Infinity]]", "response_json_invalid"),
    (b"[[-Infinity]]", "response_json_invalid"),
    (b"[[1e309]]", "vector_value_invalid"),
    (b"[[true]]", "vector_value_invalid"),
    (b'[["1"]]', "vector_value_invalid"),
    (b"[[null]]", "vector_value_invalid"),
    (b"[[]]", "vector_value_invalid"),
    (b"[]", "response_shape_invalid"),
    (b"[[1],[2]]", "response_shape_invalid"),
    (b"{}", "response_shape_invalid"),
    (b"\xff", "response_json_invalid"),
    (b"[[", "response_json_invalid"),
)


@pytest.mark.parametrize(("raw", "reason"), _TEI_INVALID_RESPONSE_CASES)
def test_tei_decoder_maps_invalid_response_to_stable_upstream_error(raw: bytes, reason: str) -> None:
    """解码边界只返回稳定上游错误，不泄漏整数溢出或解释器递归异常。"""

    with pytest.raises(EmbeddingUpstreamUnavailable) as caught:
        tei_client._decode_single_embedding(raw)
    assert caught.value.reason_code == reason


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        (b"[[0]]", (0.0,)),
        (b"[[-1,0.25,1.0]]", (-1.0, 0.25, 1.0)),
        (b"[[1e-20,1e20]]", (1e-20, 1e20)),
    ),
)
def test_tei_decoder_preserves_finite_numeric_vector(raw: bytes, expected: tuple[float, ...]) -> None:
    """正常整数、浮点数和指数表示仍解码为同一有限浮点元组。"""

    assert tei_client._decode_single_embedding(raw).vector == expected


def test_tei_decoder_maps_bounded_deep_response_to_upstream_error() -> None:
    """按实际响应字节上限构造深嵌套，不依赖解释器递归阈值。"""

    depth = (tei_client._MAXIMUM_RESPONSE_BYTES - 1) // 2
    raw = b"[" * depth + b"0" + b"]" * depth
    with pytest.raises(EmbeddingUpstreamUnavailable) as caught:
        tei_client._decode_single_embedding(raw)
    assert caught.value.reason_code == "response_json_invalid"


@pytest.mark.parametrize("shape", ("positive_integer", "negative_integer", "nested"))
def test_fixed_tei_client_rejects_decoder_limits_without_retry(shape: str) -> None:
    """真实客户端经测试传输收到异常响应后只失败一次，不重试或泄漏原始异常。"""

    if shape == "nested":
        depth = (tei_client._MAXIMUM_RESPONSE_BYTES - 1) // 2
        raw = b"[" * depth + b"0" + b"]" * depth
        reason = "response_json_invalid"
    else:
        sign = b"-" if shape == "negative_integer" else b""
        raw = b"[[" + sign + b"9" * 400 + b"]]"
        reason = "vector_value_invalid"
    calls = 0

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """只替换 HTTP 传输，保留请求、流读取和解码完整路径。"""

        nonlocal calls
        calls += 1
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, content=raw)

    async def scenario() -> None:
        """从固定客户端入口执行一次请求，并始终关闭连接池。"""

        client = FixedTeiEmbeddingClientV1(endpoints=_SERVICE_ENDPOINTS, transport=httpx2.MockTransport(handler))
        try:
            await client.embed_single("固定正文", timeout_seconds=2.0)
        finally:
            await client.aclose()

    with pytest.raises(EmbeddingUpstreamUnavailable) as caught:
        asyncio.run(scenario())
    assert caught.value.reason_code == reason
    assert calls == 1
