"""根据实例的托管边界选择 TEI 制品。向量语义由知识引擎统一编译。"""

from __future__ import annotations

from typing import Any

from agent_contracts.knowledge.primitives import KnowledgeContractError
from deploy.knowledge_base import KnowledgeInstallationError
from knowledge_base.adapters.embedding_instance import compile_embedding_instance_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1

# 官方 cpu-1.9.4 的 linux/amd64 平台清单、配置和路由程序，均按内容标识。
CPU_COMPONENT = "tei-cpu-1.9.4"
CPU_MANIFEST = "sha256:8419f533857b503ebf6ec292a95d4f1cf9c0464ac8b8abeef39518cf110e5726"
CPU_IMAGE = "sha256:8ce0330d3eae11511627a5b3eeef7001f76970ad3633d771147b57915c021dd7"
_CPU_EXECUTABLE = "157abaf15d1cf9ae906108cd5005b7a0590a8ab02355687b5412a6eab1fa5887"


def cpu_selection(candidate: dict[str, Any]) -> dict[str, Any]:
    """保留发布模型和分词策略。此 CPU 后端最多同时处理四个请求。"""
    base = EmbeddingProfileV1.from_candidate(candidate)
    features = candidate["components"][base.model_component]["enabled_feature_codes"]
    choices = [key.removesuffix("_pooling").replace("_", "-") for key in features if key.endswith("_pooling")]
    if len(choices) != 1:
        raise KnowledgeInstallationError("installation_embedding_pooling_missing")
    return {"schema_version": 1, "base_vector_digest": base.vector_profile_digest, "model": None, "runtime": {
        "component": CPU_COMPONENT, "protocol": base.protocol, "executable_sha256": _CPU_EXECUTABLE,
        "dtype": "float32", "pooling": choices[0], "max_batch_requests": 4,
    }}


def bind_embedding(
    candidate: dict[str, Any], *, gpu_uuid: str | None, external: dict[str, Any] | None, endpoint: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """外部服务只准使用本实例隔离网的既定地址和管理员核准的向量配置。"""
    if external is None and gpu_uuid is not None:
        return candidate, None
    if external is None:
        record = cpu_selection(candidate)
    else:
        if (gpu_uuid is not None or set(external) != {"endpoint", "instance", "model_id", "vector_profile_digest"}
                or external["endpoint"] != endpoint or not isinstance(external["instance"], dict)
                or "service" in external["instance"]):
            raise KnowledgeInstallationError("installation_embedding_external_invalid")
        record = dict(external["instance"])
        record["service"] = {"owner": "external", "endpoint": endpoint, "model_id": external["model_id"],
                             "vector_profile_digest": external["vector_profile_digest"]}
    try:
        active = compile_embedding_instance_v1(candidate, record)
        profile = EmbeddingProfileV1.from_candidate(active)
    except (KnowledgeContractError, KeyError, TypeError, ValueError) as error:
        raise KnowledgeInstallationError("installation_embedding_profile_invalid") from error
    if external is None:
        record["service"] = {
            "endpoint": endpoint, "owner": "managed", "model_id": "/data/" + profile.model_component,
            "vector_profile_digest": profile.vector_profile_digest,
        }
    return active, record
