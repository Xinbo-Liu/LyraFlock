"""验证评测装配的正文读取、资源清理与会话失效；数据库、HTTP、模型、安装及规范正文 I/O 均使用明确替身。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from knowledge_base import composition
from knowledge_base.adapters.filesystem import query_content
from knowledge_base.adapters.filesystem.evaluation_verification import RootRecordedEvaluationVerificationV1
from knowledge_base.adapters.filesystem.query_verification import QueryRuntimeInputsV1
from knowledge_base.adapters.postgres import evaluation_query
from knowledge_base.adapters.postgres.evaluation_analysis import PostgresEvaluationAnalysisCatalogV1
from knowledge_base.adapters.qdrant import query as qdrant_query
from knowledge_base.adapters.query import locked_tokenizer
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.adapters.tei import client as tei_client
from knowledge_base.application.analysis.document_reading import document_material_ranges_v1
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from tests.unit.knowledge_base.analysis._knowledge_reading_support import _AnalysisWorld, _freeze
from tests.unit.knowledge_base.evaluation._evaluation_query_binding_test_support import _target
from tests.unit.knowledge_base.evaluation._evaluation_query_catalog_test_support import _Catalog
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures


class _Verification(RootRecordedEvaluationVerificationV1):
    """仅替换安装和执行身份 I/O；不签发记录，也不运行任何实际评测。"""

    def __init__(self, inputs: QueryRuntimeInputsV1, events: list[str]) -> None:
        """保存本节点的安装配置与外部调用序列。"""
        self.inputs, self.events = inputs, events

    async def require_execution_identity(self) -> None:
        """记录执行身份核验的位置，以核对其先于资源读取。"""
        self.events.append("execution_identity")

    def load_runtime(self) -> QueryRuntimeInputsV1:
        """返回真实形状的配置，模型字节装载由另一个外部替身承担。"""
        self.events.append("runtime_inputs")
        return self.inputs

    def require_valid(self) -> None:
        """记录有效性检查的调用位置，不缓存任何真实通过结论。"""
        self.events.append("verification_valid")


class _InitializedCatalog(_Catalog):
    """记录目录资源创建阶段的初始化调用。"""

    async def initialize(self, *, deadline_boottime_ns: int) -> None:
        """验证装配使用三秒初始化时限。"""
        assert deadline_boottime_ns == 4_000_000_000
        self.world.calls.append("catalog_initialized")


class _Client:
    """只记录 HTTP 资源关闭；正常检索由查询核心用例覆盖。"""

    def __init__(self, events: list[str], name: str) -> None:
        """绑定本次资源名称和实际关闭调用序列。"""
        self.events, self.name = events, name

    async def aclose(self) -> None:
        """每次关闭追加一个对应资源事件，不隐藏重复关闭。"""
        self.events.append(self.name + "_closed")


@pytest.mark.parametrize("failure", ("none", "context", "index_construction"))
def test_evaluation_composition_closes_resources_and_invalidates_session(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """正文读取使用注入的执行器；正常退出、调用者异常或索引客户端构造失败时关闭已创建的 HTTP 客户端，
    并使已交付会话失效。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示隔离外部资源与规范文件 I/O，并固定平台时钟读取。
        failure（str）表示三个资源退出分支，不改变被测工厂或查询核心。
    """
    events: list[str] = []
    world = _AnalysisWorld(nodes=1)
    raw = (Path(__file__).parents[4] / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    inputs = QueryRuntimeInputsV1(
        KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION),
        tokenizer_binding_from_candidate_v1(json.loads(raw)),
    )
    verification = _Verification(inputs, events)
    catalog = _InitializedCatalog(world)
    embedding, index = _Client(events, "embedding"), _Client(events, "index")
    # 平台 I/O 替身：Windows 没有 Linux BOOTTIME 原语，本节点只核固定截止传递。
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 1_000_000_000, raising=False)
    monkeypatch.setattr(locked_tokenizer, "LockedTokenizerV1", lambda **_kwargs: world)
    monkeypatch.setattr(evaluation_query, "PostgresEvaluationQueryCatalogV1", lambda *_args, **_kwargs: catalog)
    monkeypatch.setattr(tei_client, "FixedTeiEmbeddingClientV1", lambda **_kwargs: embedding)
    monkeypatch.setattr(query_content, "read_canonical_object_v1", lambda **_kwargs: next(iter(world.raw.values())))

    async def run_canonical_read(operation: Callable[[], bytes]) -> bytes:
        """执行内存文件替身并记录调用，不创建线程。"""
        events.append("canonical_read")
        return operation()

    def create_index(**_kwargs: object) -> _Client:
        """只在索引客户端构造处注入异常，实际 finally 清理仍由正式装配执行。"""
        if failure == "index_construction":
            raise RuntimeError("index construction failure")
        return index

    monkeypatch.setattr(qdrant_query, "FixedQdrantKnowledgeQueryV1", create_index)

    async def scenario() -> None:
        """进入装配异步上下文，验证退出后的会话在任何查询 I/O 前拒绝复用。"""
        if failure == "index_construction":
            with pytest.raises(RuntimeError, match="index construction failure"):
                async with composition._build_evaluation_session_v1(
                    _target(), verification, run_canonical_read=run_canonical_read,
                ):
                    pytest.fail("failed index construction must not yield a session")
        else:
            try:
                async with composition._build_evaluation_session_v1(
                    _target(), verification, run_canonical_read=run_canonical_read,
                ) as session:
                    session._require_open()
                    analysis = session.analysis
                    assert isinstance(analysis, KnowledgeAnalysisServiceV1)
                    assert isinstance(analysis._catalog, PostgresEvaluationAnalysisCatalogV1)
                    assert id(analysis._catalog._candidate) == id(catalog)
                    assert id(analysis._content) == id(session._core._content)
                    authority = await _freeze(world)
                    original_range = document_material_ranges_v1(authority.materials)[0]
                    assert await analysis._content.read_analysis_unit(
                        authority=authority, original_range=original_range, deadline_boottime_ns=20_000_000_000,
                    ) == world.raw[original_range.material_ref]
                    if failure == "context":
                        raise RuntimeError("caller failure")
            except RuntimeError as error:
                assert failure == "context" and str(error) == "caller failure"
            with pytest.raises(ValueError, match="evaluation query session closed"):
                await session.evaluate_query(fixtures._request())
            with pytest.raises(ValueError, match="evaluation query session closed"):
                _ = session.analysis
            with pytest.raises(ValueError, match="unavailable or changed"):
                async with analysis._catalog.session(deadline_boottime_ns=2_000_000_000):
                    pytest.fail("retained analysis must reject closed candidate before database I/O")

    asyncio.run(scenario())
    assert events[:2] == ["execution_identity", "runtime_inputs"]
    assert world.calls[0] == "catalog_initialized"
    assert events.count("canonical_read") == (0 if failure == "index_construction" else 1)
    assert [event for event in events if event.endswith("_closed")] == (
        ["embedding_closed"] if failure == "index_construction" else ["index_closed", "embedding_closed"]
    )
