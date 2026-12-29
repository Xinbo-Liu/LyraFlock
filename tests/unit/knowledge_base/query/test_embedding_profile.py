"""嵌入配置、分词绑定和索引切换的回归测试。"""

import json
from dataclasses import replace
from typing import Any

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.adapters.qdrant.collection_schema import expected_collection_schema_v1
from knowledge_base.adapters.qdrant.point_protocol import _float32_values_and_bytes
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.build.vector_build import DenseVectorV1
from knowledge_base.domain.foundation.content import ContentContractError
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.docs.knowledge_base.sync_embedding import projection

_CANDIDATE = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"


def _candidate() -> dict[str, Any]:
    """读取项目本次发布候选，独立副本只在内存中变异。"""
    return dict(json.loads(_CANDIDATE.read_bytes()))


def test_runtime_profile_has_one_source_of_truth() -> None:
    """运行映射必须能从同一次发布的完整候选逐字节重现。"""
    candidate = _candidate()
    active = installed_embedding_profile_v1()
    assert active == EmbeddingProfileV1.from_candidate(candidate)
    assert json.loads(projection(_CANDIDATE)) == active.as_document()
    active.require_binding(tokenizer_binding_from_candidate_v1(candidate).identity,
                           bytes.fromhex(active.vector_profile_digest[7:]))
    active.require_index({"vector_profile_digest": active.vector_profile_digest})
    with pytest.raises(KnowledgeContractError, match="rebuild_required"):
        active.require_index({})


@pytest.mark.parametrize("change", ["same_width", "dimension", "instruction", "tokenizer", "distance"])
def test_profile_changes_require_a_distinct_collection(change: str) -> None:
    """权重、分词、指令、维度和度量均影响复用与查询资格。"""
    candidate = _candidate()
    original = installed_embedding_profile_v1()
    model = candidate["components"][original.model_component]
    params = model["fixed_parameters"]
    dense = candidate["fixed_policies"]["retrieval"]["qdrant"]["dense_vector"]
    if change in ("same_width", "tokenizer"):
        purpose = "embedding_weights" if change == "same_width" else "tokenizer_graph"
        target = next(f for f in candidate["model_files"].values() if f["purpose_code"] == purpose)
        target["sha256"] = "c" * 64
    elif change == "dimension":
        params["dimension"] = dense["dimension"] = 512 if original.dimension != 512 else 768
    elif change == "instruction":
        params.update(query_instruction="检索：{query}", document_instruction="资料：{document}")
    else:
        dense["distance"] = "Dot" if original.distance == "Cosine" else "Cosine"
    switched = EmbeddingProfileV1.from_candidate(candidate)
    assert switched.vector_profile_digest != original.vector_profile_digest
    with pytest.raises(KnowledgeContractError, match="rebuild_required"):
        switched.require_index({"vector_profile_digest": original.vector_profile_digest})
    with pytest.raises(KnowledgeContractError, match="binding_mismatch"):
        switched.require_binding(tokenizer_binding_from_candidate_v1(candidate).identity,
                                 bytes.fromhex(original.vector_profile_digest[7:]))
    assert expected_collection_schema_v1(switched)["vectors"] == {
        "dense": {"size": params["dimension"], "distance": dense["distance"], "datatype": "float32"},
    }
    if change == "instruction":
        assert switched.render("{document}", query=True) == "检索：{document}"
        assert switched.render("{query}", query=False) == "资料：{query}"
    values = (1.0,) + (0.0,) * (switched.dimension - 1)
    vector = DenseVectorV1(values, switched.dimension)
    assert len(_float32_values_and_bytes(vector)[1]) == 4 * switched.dimension


@pytest.mark.parametrize("change", ["mount", "truncate", "dimension", "flag", "missing_weights", "mixed_revision"])
def test_mismatched_deployment_is_rejected(change: str) -> None:
    """服务参数和文件身份不能单方面变更。"""
    candidate = _candidate()
    active = installed_embedding_profile_v1()
    serving = candidate["components"][active.runtime_component]["fixed_parameters"]
    if change == "mount":
        candidate["fixed_policies"]["deployment"]["services"]["kb-tei"]["mounts"][0]["read_only"] = False
    elif change == "truncate":
        serving["embed_request"]["fixed_values"]["truncate"] = True
    elif change == "dimension":
        candidate["components"][active.model_component]["fixed_parameters"]["dimension"] += 1
    elif change == "flag":
        serving["startup_argv"].append("--model-id=/tmp/other")
    else:
        files = candidate["model_files"]
        key = next(k for k, f in files.items() if f["purpose_code"] == "embedding_weights")
        if change == "missing_weights":
            del files[key]
        else:
            files[key]["revision"] = "e" * 40
    with pytest.raises(KnowledgeContractError):
        EmbeddingProfileV1.from_candidate(candidate)


def test_wordpiece_layout_does_not_require_bpe_merge_ranks() -> None:
    """文件用途由锁定布局决定，不能给缺失合并表的 BPE 自动降级。"""
    original = tokenizer_binding_from_candidate_v1(_candidate())
    ranks = tuple(f for f in original.model_files if f.semantic_code == "merge_ranks")
    wordpiece = tuple(f for f in original.model_files if f.semantic_code != "merge_ranks")
    assert len(wordpiece) == 3
    assert replace(original, tokenizer_layout="WordPiece", model_files=wordpiece).file_for("vocabulary")
    with pytest.raises(ContentContractError):
        replace(original, tokenizer_layout="BPE", model_files=wordpiece)
    if ranks:
        with pytest.raises(ContentContractError):
            replace(original, tokenizer_layout="WordPiece")
