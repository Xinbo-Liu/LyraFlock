"""本机嵌入实例的完整性、同维拒绝和请求前身份检查。"""

import asyncio
import json
from copy import deepcopy
from typing import Any

import httpx2
import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters import embedding_instance as instance
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1, packaged_embedding_profile_v1
from knowledge_base.adapters.tei.client import FixedTeiEmbeddingClientV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.ports.embedding import EmbeddingUpstreamUnavailable
from scripts.common.repository_layout import REPOSITORY_ROOT

pytestmark = pytest.mark.unit


def _settings() -> tuple[dict[str, Any], dict[str, Any]]:
    """构造独立的运行选择，不覆盖发行文件或共享测试进程中的缓存。"""
    lock = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    return json.loads(lock.read_bytes()), {
        "schema_version": 1, "base_vector_digest": packaged_embedding_profile_v1().vector_profile_digest,
        "model": None, "runtime": {
            "component": "runtime-local", "executable_sha256": "a" * 64, "protocol": "tei_internal_http_v1",
            "dtype": "float32", "pooling": "last-token", "max_batch_requests": 4,
        },
    }


def test_separate_instance_has_distinct_reproducible_index() -> None:
    """只切换推理实例也必须产生新摘要，旧向量不得冒用。"""
    candidate, record = _settings()
    original = deepcopy(candidate)
    first = instance.compile_embedding_instance_v1(candidate, record)
    assert candidate == original
    assert first == instance.compile_embedding_instance_v1(original, record)
    before, after = packaged_embedding_profile_v1(), EmbeddingProfileV1.from_candidate(first)
    assert after.dimension == before.dimension and after.model_component == before.model_component
    assert before.vector_profile_digest != after.vector_profile_digest
    with pytest.raises(KnowledgeContractError, match="rebuild_required"):
        after.require_index(before.as_document())
    record["runtime"]["executable_sha256"] = "b" * 64
    second = instance.compile_embedding_instance_v1(candidate, record)
    assert after.vector_profile_digest != EmbeddingProfileV1.from_candidate(second).vector_profile_digest


@pytest.mark.parametrize(("field", "value"), [
    ("component", "../profile"), ("component", "bad/target"), ("pooling", "unknown"), ("dtype", "none"),
    ("executable_sha256", "x" * 64), ("max_batch_requests", True), ("max_batch_requests", 9999),
    ("protocol", "unknown"), ("url", "http://example.invalid"), ("auto_truncate", True), ("flags", []),
])
def test_runtime_input_cannot_change_policy(field: str, value: object) -> None:
    """实例不能指定网络、任意启动参数或改变截断策略。"""
    candidate, record = _settings()
    record["runtime"][field] = value
    with pytest.raises(KnowledgeContractError):
        instance.compile_embedding_instance_v1(candidate, record)


def test_wordpiece_mount_and_tokenizer_are_bound() -> None:
    """同时替换模型与分词布局时重新生成只读卷，不允许缺文件和目录逃逸。"""
    candidate, record = _settings()
    model: dict[str, Any] = {
        "component": "second", "repository": "org/second", "revision": "c" * 40, "tokenizer_layout": "WordPiece",
        "dimension": 512, "distance": "Cosine", "document_instruction": "", "query_instruction": "检索 {query}",
        "query_max_tokens": 256, "document_max_tokens": 512,
        "files": dict.fromkeys(("config.json", "model.safetensors", "vocab.txt", "tokenizer.json",
                               "tokenizer_config.json", "sentence_bert_config.json"), "1" * 64),
    }
    record.update(model=model)
    record["runtime"]["pooling"] = "cls"
    switched = instance.compile_embedding_instance_v1(candidate, record)
    active = EmbeddingProfileV1.from_candidate(switched)
    assert (active.dimension, active.repository, active.model_component) == (512, "org/second", "second")
    assert active.render("事实", query=True) == "检索 事实"
    services = switched["fixed_policies"]["deployment"]["services"]
    assert services["kb-tei"]["mounts"][0]["container_target"] == "/data/second"
    variants: tuple[dict[str, Any], ...] = (
        {"component": "../private"}, {"revision": "latest"}, {"tokenizer_layout": "BPE"},
        {"files": {}}, {"files": {**model["files"], "../tokenizer.json": "1" * 64}},
    )
    for bad in variants:
        with pytest.raises(KnowledgeContractError):
            instance.compile_embedding_instance_v1(candidate, record | {"model": model | bad})


@pytest.mark.parametrize("change", ["dtype", "name", "pooling", "truncate",
                                    "selection", "revision", "digest", "destination", "valid"])
def test_no_document_disclosure_before_instance_check(monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """每次发送正文前核对本进程配置与运行状态，错配时不发送原文。"""
    from knowledge_base.adapters.tei import client

    candidate, settings = _settings()
    profile = EmbeddingProfileV1.from_candidate(instance.compile_embedding_instance_v1(candidate, settings))
    endpoint = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION).tei_url
    settings["service"] = {
        "owner": "external", "model_id": "/srv/embedding",
        "endpoint": "http://unapproved" if change == "destination" else endpoint,
        "vector_profile_digest": profile.vector_profile_digest,
    }
    raw = json.dumps(settings).encode()
    monkeypatch.setattr(instance, "_read_instance", lambda: raw if change != "selection" else None)
    monkeypatch.setattr(instance, "pinned_instance_v1", lambda: raw)
    monkeypatch.setattr(client, "pinned_instance_v1", lambda: raw)
    monkeypatch.setattr("knowledge_base.adapters.embedding_instance.installed_embedding_profile_v1", lambda: profile)
    seen = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        """刻意在相同地址返回配置漂移，验证内容只会送往匹配的实例。"""
        seen.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx2.Response(200, json=[[1.0] + [0.0] * (profile.dimension - 1)])
        assert not request.content
        return httpx2.Response(200, json={
            "model_sha": "a" * 40 if change == "revision" else None,
            "served_model_name": "wrong" if change == "digest" else profile.vector_profile_digest,
            "model_id": "/data/" + profile.model_component if change == "name" else "/srv/embedding",
            "model_dtype": "float16" if change == "dtype" else "float32", "auto_truncate": change == "truncate",
            "model_type": {"embedding": {"pooling": "cls" if change == "pooling" else "last_token"}},
            "max_input_length": profile.document_max_tokens, "max_batch_requests": 4,
        })

    async def invoke() -> None:
        """经过实际客户端发送请求并释放连接。"""
        transport = httpx2.MockTransport(respond)
        endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
        adapter = FixedTeiEmbeddingClientV1(endpoints=endpoints, transport=transport)
        try:
            await adapter.embed_single("未公开的正文", timeout_seconds=1)
        finally:
            await adapter.aclose()

    if change == "valid":
        asyncio.run(invoke())
        assert seen == [("GET", "/info"), ("POST", "/embed")]
    else:
        with pytest.raises(EmbeddingUpstreamUnavailable):
            asyncio.run(invoke())
        assert seen == [("GET", "/info")]
