"""验证向量构建在上游异常、数值越界和截止失效时保持失败分类及副作用边界。"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx2
import pytest

from knowledge_base.adapters.build import qdrant_build_writer as writer_module
from knowledge_base.adapters.build.qdrant_build_writer import QdrantBuildWriterAdapterV1
from knowledge_base.adapters.qdrant import protocol as qdrant_protocol
from knowledge_base.adapters.qdrant.client import FixedQdrantBuildClientV1
from knowledge_base.adapters.qdrant.point_protocol import _float32_values_and_bytes, qdrant_point_write_digest_v1
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
    QdrantJsonObjectV1,
    QdrantUpsertResultUnknown,
    QdrantUpstreamUnavailable,
    ValidatedQdrantWriterJwtV1,
    consume_qdrant_writer_jwt_handoff_v1,
)
from knowledge_base.adapters.tei.client import FixedTeiEmbeddingClientV1
from knowledge_base.domain.build.vector_build import (
    AbsoluteBuildDeadlineV1,
    BuildAttemptIdentityV1,
    BuildVectorPointV1,
    DenseVectorV1,
    VectorBuildResultUnknown,
    VectorBuildUnavailable,
    VectorWriteBatchRequestV1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.ports.embedding import (
    EmbeddingRequestTimedOut,
    EmbeddingServiceUnavailable,
    EmbeddingUpstreamUnavailable,
)

_ATTEMPT = "018f0a12-3456-7001-8000-000000000001"
_CREDENTIAL = "018f0a12-3456-7001-8000-000000000002"
_SPACE = "018f0a12-3456-7001-8000-000000000003"
_WORKER = "018f0a12-3456-7001-8000-000000000004"
_COLLECTION = "kb_" + _SPACE.replace("-", "") + "_" + _ATTEMPT.replace("-", "")
_CONTROL_COLLECTION = "kb_credential_" + _SPACE.replace("-", "")
_EXPIRY = datetime(2026, 8, 31, tzinfo=UTC)


def _segment(raw: bytes) -> str:
    """将测试 JSON 编成规范无填充段，不持有真实签发凭据。"""

    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _handoff(*, section: str = "none", shape: str = "none") -> bytearray:
    """仅在一个声明节点注入越界值，其余绑定保持合法。"""

    header = b'{"alg":"HS256","typ":"JWT"}'
    claims = json.dumps(
        {
            "access": [{"access": "rw", "collection": _COLLECTION}],
            "exp": int(_EXPIRY.timestamp()) - 30,
            "sub": _ATTEMPT,
            "value_exists": {
                "collection": _CONTROL_COLLECTION,
                "matches": [
                    {"key": "credential_ref", "value": _CREDENTIAL},
                    {"key": "attempt_ref", "value": _ATTEMPT},
                    {"key": "state", "value": "active"},
                ],
            },
        },
        separators=(",", ":"),
    ).encode()
    if section != "none":
        value = _invalid_json_value(shape)
        replacement = b'{"extra":' + value + b"}"
        if section == "header":
            header = replacement
        else:
            claims = replacement
    return bytearray(".".join((_segment(header), _segment(claims), _segment(bytes(range(32))))).encode())


def _consume(raw: bytearray) -> ValidatedQdrantWriterJwtV1:
    """经公开交接入口执行真实声明校验及缓冲区清零。"""

    return consume_qdrant_writer_jwt_handoff_v1(
        raw,
        attempt_ref=_ATTEMPT,
        collection_ref=_COLLECTION,
        writer_credential_ref=_CREDENTIAL,
        credential_collection_ref=_CONTROL_COLLECTION,
        credential_expires_at=_EXPIRY,
    )


def _invalid_json_value(shape: str) -> bytes:
    """在固定字节容量内构造数值溢出或结构深度反例。"""

    if shape == "depth":
        depth = qdrant_protocol._MAXIMUM_JSON_DEPTH + 1
        return b"[" * depth + b"0" + b"]" * depth
    return (b"-" if shape == "negative" else b"") + b"9" * 400


@pytest.mark.parametrize("shape", ("positive", "negative"))
@pytest.mark.parametrize("direction", ("encode", "decode"))
def test_json_numeric_overflow_is_a_validation_error(shape: str, direction: str) -> None:
    """大整数必须通过 ValueError 拒绝，使请求与响应各自保留既有失败分类。"""

    raw = _invalid_json_value(shape)
    with pytest.raises(ValueError):
        if direction == "encode":
            qdrant_protocol.encode_json_object({"value": int(raw)})
        else:
            qdrant_protocol.decode_json_object(b'{"value":' + raw + b"}")


@pytest.mark.parametrize("section", ("header", "claims"))
@pytest.mark.parametrize("shape", ("positive", "negative", "depth"))
def test_handoff_maps_all_tree_rejections_and_always_zeroes_input(section: str, shape: str) -> None:
    """JSON 解析后的树校验也属于凭据边界，失败必须清零且不泄漏通用异常。"""

    raw = _handoff(section=section, shape=shape)
    size = len(raw)
    try:
        with pytest.raises(QdrantCredentialError, match="不是严格 JSON 对象"):
            _consume(raw)
    finally:
        assert raw == bytes(size)


def test_valid_handoff_preserves_identity_and_zeroes_input() -> None:
    """正常声明保持原样绑定，修改不能影响合法凭据或清零责任。"""

    raw = _handoff()
    size = len(raw)
    credential = _consume(raw)
    assert raw == bytes(size)
    assert credential.attempt_ref == _ATTEMPT
    assert credential.collection_ref == _COLLECTION
    assert credential.expires_at_unix == int(_EXPIRY.timestamp()) - 30


class _Response:
    """仅替代 HTTP 库响应对象，保留生产流读取和 JSON 解码路径。"""

    status_code = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        """返回一次完整响应，不访问网络或模拟解析结果。"""

        yield self.raw



class _Transport:
    """记录真实请求方法调用次数与响应资源释放，不模拟客户端决策。"""

    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        self.calls = 0
        self.closed = 0

    @asynccontextmanager
    async def stream(self, *_args: object, **_kwargs: object) -> AsyncIterator[_Response]:
        """保证响应读取成功或失败都释放一次测试传输。"""

        self.calls += 1
        try:
            yield _Response(self.raw)
        finally:
            self.closed += 1


def _client_at_transport_boundary(
    monkeypatch: pytest.MonkeyPatch,
    transport: _Transport,
) -> FixedQdrantBuildClientV1:
    """注入连接池边界；完整调用公开方法，不运行 HTTP 库构造器或替换解析函数。"""

    client = object.__new__(FixedQdrantBuildClientV1)
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    for name, value in (
        ("_client", transport),
        ("_closed", False),
        ("_origin", endpoints.qdrant_origin),
        ("_authority", endpoints.qdrant_authority),
    ):
        monkeypatch.setattr(client, name, value, raising=False)
    return client


@pytest.mark.parametrize("operation", ("get_collection", "get_points", "upsert_points"))
@pytest.mark.parametrize("shape", ("positive", "negative", "depth"))
def test_response_rejection_preserves_unknown_write_and_closes_once(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    shape: str,
) -> None:
    """写请求已发出后的非法响应必须结果未知；只读失败不得伪装为写结果。"""

    transport = _Transport(b'{"value":' + _invalid_json_value(shape) + b"}")
    client = _client_at_transport_boundary(monkeypatch, transport)
    credential = _consume(_handoff())

    async def execute() -> None:
        """执行三项真实公开操作之一，让生产代码决定异常类别。"""

        if operation == "get_collection":
            await client.get_collection(collection_ref=_COLLECTION, credential=credential, timeout_seconds=2.0)
        elif operation == "get_points":
            await client.get_points(
                collection_ref=_COLLECTION, point_ids=(_ATTEMPT,), credential=credential, timeout_seconds=2.0
            )
        else:
            await client.upsert_points(
                collection_ref=_COLLECTION, points=({"id": _ATTEMPT},), credential=credential, timeout_seconds=2.0
            )

    with pytest.raises(QdrantUpstreamUnavailable) as caught:
        asyncio.run(execute())
    if operation == "upsert_points":
        assert type(caught.value) is QdrantUpsertResultUnknown
        assert caught.value.reason_code == "upsert_response_unverifiable"
    else:
        assert type(caught.value) is QdrantUpstreamUnavailable
        assert caught.value.reason_code == "response_json_invalid"
    assert (transport.calls, transport.closed) == (1, 1)


@pytest.mark.parametrize("shape", ("positive", "negative"))
def test_request_numeric_rejection_happens_before_any_network(
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    """请求本身非法时不能发送，也不能声称已写入而进入结果未知对账。"""

    transport = _Transport(b"{}")
    client = _client_at_transport_boundary(monkeypatch, transport)
    with pytest.raises(ValueError):
        asyncio.run(
            client.upsert_points(
                collection_ref=_COLLECTION,
                points=({"value": int(_invalid_json_value(shape))},),
                credential=_consume(_handoff()),
                timeout_seconds=2.0,
            )
        )
    assert (transport.calls, transport.closed) == (0, 0)


@pytest.mark.parametrize(
    "raw",
    (
        pytest.param(b'{"x":1,"x":2}', id="duplicate-key"),
        pytest.param(b'{"x":NaN}', id="nan"),
        pytest.param(b'{"x":Infinity}', id="infinity"),
        pytest.param(b'{"x":1e309}', id="float-overflow"),
        pytest.param(b"[]", id="array-root"),
        pytest.param(b"\xff", id="invalid-utf8"),
    ),
)
def test_existing_json_rejections_are_preserved(raw: bytes) -> None:
    """JSON 对象解码拒绝重复键、非有限数、非法根类型和非法 UTF-8。"""

    with pytest.raises(ValueError):
        qdrant_protocol.decode_json_object(raw)


def test_finite_json_values_remain_unchanged() -> None:
    """允许的空值、有限数、布尔值、文本和容器经 JSON 编解码后保持原值。"""

    value: dict[str, object] = {"items": [None, True, False, "正文", -1, 0, 0.5, 1e300]}
    raw = qdrant_protocol.encode_json_object(value)
    assert qdrant_protocol.decode_json_object(raw) == value


class _WriterClock:
    """把数据库 UTC 期限与请求单调预算分开注入，不进行真实等待。"""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.monotonic_ns = 0

    def utc_now(self) -> datetime:
        """返回当前注入的实际 UTC 时刻。"""

        return self.now


def _write_request() -> VectorWriteBatchRequestV1:
    """生成有效领域点和二十四小时凭据身份，调用预算独立设置为六十秒。"""

    attempt = BuildAttemptIdentityV1(
        space_ref=_SPACE,
        attempt_ref=_ATTEMPT,
        collection_ref=_COLLECTION,
        writer_credential_ref=_CREDENTIAL,
        started_at=_EXPIRY - timedelta(hours=24),
        credential_expires_at=_EXPIRY,
        worker_start_ref=_WORKER,
        state="running",
    )
    text = "期限边界证据"
    digest = "sha256:" + sha256(text.encode()).hexdigest()
    point = BuildVectorPointV1(
        evidence_unit_ref="018f0a12-3456-7001-8000-000000000005",
        material_ref="018f0a12-3456-7001-8000-000000000006",
        unit_identity_digest=digest,
        dense_vector=DenseVectorV1(values=(1.0,) + (0.0,) * 1023, dimension=1024),
        dense_input_digest=digest,
        lexical_text=text,
        lexical_input_digest=digest,
        required_relations_digest=digest, source_ref="018f0a12-3456-7001-8000-000000000007",
    )
    return VectorWriteBatchRequestV1(
        attempt=attempt,
        points=(point,),
        deadline=AbsoluteBuildDeadlineV1(monotonic_deadline_ns=60_000_000_000),
    )


class _WriterClient:
    """仅替代三项 Qdrant 端口，记录动作、预算和原点；期限裁决完全交给真实适配器。"""

    def __init__(
        self,
        clock: _WriterClock,
        *,
        advances: dict[str, float] | None = None,
        unknown_first: bool = False,
        missing: bool = False,
    ) -> None:
        self.clock = clock
        self.advances = advances or {}
        self.unknown_first = unknown_first
        self.missing = missing
        self.actions: list[str] = []
        self.budgets: list[float] = []
        self.batches: list[tuple[dict[str, object], ...]] = []

    def _record(self, action: str, timeout_seconds: float) -> None:
        """记录外部调用后推进 UTC，模拟预检或回读消耗数据库硬期限。"""

        self.actions.append(action)
        self.budgets.append(timeout_seconds)
        self.clock.now += timedelta(seconds=self.advances.get(action, 0.0))

    async def get_collection(
        self,
        *,
        collection_ref: str,
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """返回独立写明的合法集合字段，避免测试期望从受测常量派生。"""

        assert collection_ref == credential.collection_ref == _COLLECTION
        self._record("preflight", timeout_seconds)
        return QdrantJsonObjectV1(
            {
                "status": "ok",
                "result": {
                    "config": {
                        "params": {
                            "vectors": {"dense": {"size": 1024, "distance": "Cosine", "datatype": "float32"}},
                            "sparse_vectors": {"lexical_bm25": {"modifier": "idf"}},
                        },
                        "hnsw_config": {"m": 16, "ef_construct": 100, "full_scan_threshold": 10000},
                        "quantization_config": None,
                    },
                    "payload_schema": {
                        "material_ref": {"data_type": "keyword"}, "source_ref": {"data_type": "keyword"},
                    },
                },
            }
        )

    async def upsert_points(
        self,
        *,
        collection_ref: str,
        points: tuple[dict[str, object], ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """首次可报告结果未知；补写仍记录为独立动作，以核对禁止越期重试。"""

        assert collection_ref == credential.collection_ref == _COLLECTION
        first = not self.batches
        self.batches.append(points)
        self._record("repair" if self.unknown_first and not first else "write", timeout_seconds)
        if first and self.unknown_first:
            raise QdrantUpsertResultUnknown("test_unknown")
        return QdrantJsonObjectV1({"status": "ok", "result": {"status": "completed"}})

    async def get_points(
        self,
        *,
        collection_ref: str,
        point_ids: tuple[str, ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """返回明确缺失或与原点一致的回读，保留生产对账分支。"""

        assert collection_ref == credential.collection_ref == _COLLECTION
        assert point_ids == tuple(point["id"] for point in self.batches[0])
        self._record("readback", timeout_seconds)
        records: list[object] = []
        if not self.missing:
            for point in self.batches[0]:
                vectors = point["vector"]
                assert isinstance(vectors, dict)
                records.append(
                    {
                        "id": point["id"],
                        "payload": point["payload"],
                        "vector": {"dense": vectors["dense"], "lexical_bm25": {"indices": [1], "values": [0.5]}},
                    }
                )
        return QdrantJsonObjectV1({"status": "ok", "result": records})


def _writer(clock: _WriterClock, client: _WriterClient) -> QdrantBuildWriterAdapterV1:
    """装配真实写适配器及真实凭据解析，只有外部端口和时钟被替换。"""

    return QdrantBuildWriterAdapterV1(
        client=client,
        worker_start_ref=_WORKER,
        credential_loader=lambda _attempt: _consume(_handoff()),
        utc_now=clock.utc_now,
        monotonic_ns=lambda: clock.monotonic_ns,
    )


@pytest.mark.parametrize("phase", ("preflight", "write", "readback"))
@pytest.mark.parametrize("advance", (1.0, 1.5))
def test_writer_never_starts_next_external_action_after_execution_expiry(phase: str, advance: float) -> None:
    """预检、首次写或回读耗尽硬期限后，不允许再写入、回读或补写；失败释放串行锁。"""

    request = _write_request()
    clock = _WriterClock(request.attempt.execution_expires_at - timedelta(seconds=1))
    client = _WriterClient(clock, advances={phase: advance}, unknown_first=True, missing=True)
    writer = _writer(clock, client)
    expected_error = VectorBuildResultUnknown if phase == "write" else VectorBuildUnavailable
    with pytest.raises(expected_error):
        asyncio.run(writer.write_batch(request))
    expected_actions = {
        "preflight": ["preflight"],
        "write": ["preflight", "write"],
        "readback": ["preflight", "write", "readback"],
    }
    assert client.actions == expected_actions[phase]
    assert not writer._writer_lock.locked()


def test_writer_caps_each_network_budget_to_remaining_execution_window() -> None:
    """剩余两秒硬期限逐阶段扣减，不能把六十秒调用预算原样交给上游。"""

    request = _write_request()
    clock = _WriterClock(request.attempt.execution_expires_at - timedelta(seconds=2))
    client = _WriterClient(
        clock,
        advances={"preflight": 0.5, "write": 0.5, "readback": 0.5},
        unknown_first=True,
        missing=True,
    )
    result = asyncio.run(_writer(clock, client).write_batch(request))
    assert client.actions == ["preflight", "write", "readback", "repair"]
    assert client.budgets == [2.0, 1.5, 1.0, 0.5]
    assert client.batches[1] == client.batches[0]
    assert result.repaired_missing_count == 1


def test_writer_preserves_shorter_monotonic_deadline_and_matched_no_replay() -> None:
    """调用方预算比数据库窗口短时仍优先；对账已一致绝不再次写入。"""

    request = _write_request()
    clock = _WriterClock(request.attempt.started_at + timedelta(hours=1))
    clock.monotonic_ns = 59_000_000_000
    client = _WriterClient(clock, unknown_first=True)
    result = asyncio.run(_writer(clock, client).write_batch(request))
    assert client.actions == ["preflight", "write", "readback"]
    assert client.budgets == [1.0, 1.0, 1.0]
    assert result.reconciliation_used is True
    assert result.repaired_missing_count == 0


def test_writer_reuses_same_live_session_without_repeating_preflight() -> None:
    """时限复核不能重新加载凭据或把每批写入变成重复集合预检。"""

    request = _write_request()
    clock = _WriterClock(request.attempt.started_at + timedelta(hours=1))
    client = _WriterClient(clock)
    writer = _writer(clock, client)

    async def execute() -> None:
        """在同一事件循环内连续写入两个固定批次。"""

        await writer.write_batch(request)
        await writer.write_batch(request)

    asyncio.run(execute())
    assert client.actions == ["preflight", "write", "write"]
    assert client.budgets == [60.0, 60.0, 60.0]
    assert not writer._writer_lock.locked()


@pytest.mark.parametrize("offset", (-1, 20 * 3600))
def test_writer_rejects_inactive_attempt_before_network(offset: int) -> None:
    """任务未开始或达到截止时零网络，不能通过扩大请求预算绕过数据库窗口。"""

    request = _write_request()
    clock = _WriterClock(request.attempt.started_at + timedelta(seconds=offset))
    client = _WriterClient(clock)
    writer = _writer(clock, client)
    with pytest.raises(VectorBuildUnavailable, match="qdrant_build_attempt_expired"):
        asyncio.run(writer.write_batch(request))
    assert client.actions == []
    assert not writer._writer_lock.locked()


@pytest.mark.parametrize("count", (1, 16))
@pytest.mark.parametrize("outcome", ("completed", "matched", "missing"))
def test_each_source_vector_is_frozen_once_for_digest_wire_and_readback(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    outcome: str,
) -> None:
    """一个点只执行一次 float32 转换；摘要、实际写入和回读都复用该次冻结身份。"""

    original = _write_request()
    points = tuple(
        replace(original.points[0], evidence_unit_ref=f"018f0a12-3456-7001-8000-{index:012x}")
        for index in range(1, count + 1)
    )
    request = replace(original, points=points)
    expected_digests = tuple(qdrant_point_write_digest_v1(point) for point in points)
    clock = _WriterClock(request.attempt.started_at + timedelta(hours=1))
    client = _WriterClient(clock, unknown_first=outcome != "completed", missing=outcome == "missing")
    observed: list[DenseVectorV1] = []

    def record_freeze(vector: DenseVectorV1) -> tuple[tuple[float, ...], bytes]:
        """只计数，不替代转换、精度回读或领域 L2 检查。"""

        observed.append(vector)
        return _float32_values_and_bytes(vector)

    monkeypatch.setattr(writer_module, "_float32_values_and_bytes", record_freeze)
    result = asyncio.run(_writer(clock, client).write_batch(request))

    assert len(observed) == count
    assert result.point_refs == tuple(point.evidence_unit_ref for point in points)
    for record, expected in zip(client.batches[0], expected_digests, strict=True):
        payload = record["payload"]
        assert isinstance(payload, dict) and payload["point_write_digest"] == expected
    if outcome == "missing":
        assert client.batches[1] == client.batches[0]
        assert result.repaired_missing_count == count
    elif outcome == "matched":
        assert client.actions == ["preflight", "write", "readback"]
        assert len(client.batches) == 1
    else:
        assert client.actions == ["preflight", "write"]


@pytest.mark.parametrize(
    ("failure_type", "reason_code"),
    [
        (httpx2.ConnectTimeout, "deadline_exceeded"),
        (httpx2.ReadTimeout, "deadline_exceeded"),
        (httpx2.WriteTimeout, "deadline_exceeded"),
        (httpx2.PoolTimeout, "deadline_exceeded"),
        (TimeoutError, "deadline_exceeded"),
        (httpx2.ConnectError, "network_error"),
        (asyncio.CancelledError, None),
    ],
)
def test_tei_transport_failure_preserves_timeout_and_cancellation(
    failure_type: type[BaseException], reason_code: str | None
) -> None:
    """供应商超时不能被 HTTPError 父类吞成网络故障；取消直接传播且不重试。"""
    async def scenario() -> None:
        calls = 0
        failure = failure_type("test-only-failure")

        async def handler(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            raise failure

        client = FixedTeiEmbeddingClientV1(
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
            transport=httpx2.MockTransport(handler),
        )
        try:
            if reason_code is None:
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await client.embed_single("验证文本", timeout_seconds=1.0)
                assert cancelled.value is failure
            else:
                with pytest.raises(EmbeddingUpstreamUnavailable) as caught:
                    await client.embed_single("验证文本", timeout_seconds=1.0)
                expected = (
                    EmbeddingRequestTimedOut if reason_code == "deadline_exceeded" else EmbeddingServiceUnavailable
                )
                assert type(caught.value) is expected
                assert caught.value.reason_code == reason_code
                assert caught.value.__cause__ is failure
            assert calls == 1
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_tei_stream_read_timeout_closes_response_and_preserves_category() -> None:
    """取得响应头之后读体超时，同样必须关闭流、保留超时类别且不重发。"""
    async def scenario() -> None:
        calls = 0
        closed = False

        class InterruptedBody(httpx2.AsyncByteStream):
            """先交付响应片段再触发读超时，并记录原流是否已关闭。"""

            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"["
                raise httpx2.ReadTimeout("test-only-stream-timeout")

            async def aclose(self) -> None:
                nonlocal closed
                closed = True

        async def handler(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(200, headers={"Content-Type": "application/json"}, stream=InterruptedBody())

        client = FixedTeiEmbeddingClientV1(
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
            transport=httpx2.MockTransport(handler),
        )
        try:
            with pytest.raises(EmbeddingRequestTimedOut) as caught:
                await client.embed_single("验证文本", timeout_seconds=1.0)
            assert caught.value.reason_code == "deadline_exceeded"
            assert calls == 1 and closed
        finally:
            await client.aclose()

    asyncio.run(scenario())
