"""从当前知识候选生成只读嵌入配置，建库、查询、评测和集合核验共用。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from functools import cache
from importlib.resources import files
from typing import Any

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.build.build_reuse import file_index_inputs_digest
from knowledge_base.domain.foundation.content import TokenizerIdentityV1


@dataclass(frozen=True, slots=True)
class EmbeddingProfileV1:
    """部署级不可变配置。索引摘要包括模型、分词器文件、指令、分段和检索参数。"""

    schema_version: int
    model_component: str
    repository: str
    revision: str
    runtime_component: str
    protocol: str
    dimension: int
    distance: str
    normalize: bool
    query_instruction: str
    document_instruction: str
    query_max_tokens: int
    document_max_tokens: int
    vector_profile_digest: str

    def __post_init__(self) -> None:
        """提前拒绝未知协议、非规范标识、未支持的得分方向和不完整的输入模板。"""
        if (type(self.schema_version) is not int or self.schema_version != 1
                or self.protocol != "tei_internal_http_v1"
                or self.distance not in ("Cosine", "Dot") or self.normalize is not True
                or type(self.dimension) is not int or not 1 <= self.dimension <= 4096
                or type(self.query_max_tokens) is not int or type(self.document_max_tokens) is not int
                or not 1 <= self.query_max_tokens <= self.document_max_tokens <= 8192):
            raise KnowledgeContractError("embedding_protocol_or_shape_invalid")
        if (not all(isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,126}", value)
                    for value in (self.model_component, self.runtime_component))
                or not isinstance(self.repository, str) or not self.repository.strip()
                or not isinstance(self.revision, str) or not re.fullmatch("[0-9a-f]{40}", self.revision)
                or not isinstance(self.vector_profile_digest, str)
                or not re.fullmatch("sha256:[0-9a-f]{64}", self.vector_profile_digest)):
            raise KnowledgeContractError("embedding_profile_identity_invalid")
        for template, placeholder in ((self.query_instruction, "{query}"), (self.document_instruction, "{document}")):
            if (not isinstance(template, str) or len(template.encode("utf-8")) > 4096
                    or (template and template.count(placeholder) != 1)
                    or set(template.replace(placeholder, "")).intersection("{}")):
                raise KnowledgeContractError("embedding_instruction_invalid")

    def render(self, text: str, *, query: bool) -> str:
        """只在协议边界补上指令，正文和引用仍使用来源的原始文本。"""
        if type(text) is not str or not text.strip():
            raise KnowledgeContractError("embedding_input_invalid")
        if query:
            return self.query_instruction.replace("{query}", text) if self.query_instruction else text
        return self.document_instruction.replace("{document}", text) if self.document_instruction else text

    def require_binding(self, identity: TokenizerIdentityV1, digest: bytes | None = None) -> None:
        """分词器或文件索引变更时阻止跨版本复用。"""
        if (identity != TokenizerIdentityV1(self.model_component, self.repository, self.revision)
                or (digest is not None and digest != bytes.fromhex(self.vector_profile_digest[7:]))):
            raise KnowledgeContractError("embedding_index_binding_mismatch")

    def require_index(self, record: Mapping[str, object]) -> None:
        """只接受当前知识版本成功尝试的索引，旧模型即使同维也必须重建。"""
        if record.get("vector_profile_digest") != self.vector_profile_digest:
            raise KnowledgeContractError("embedding_index_rebuild_required")

    @classmethod
    def from_candidate(cls, candidate: Mapping[str, Any]) -> EmbeddingProfileV1:
        """按角色读取已锁定的组件，校验文件归属和服务挂载，不接受客户端提供的模型或路径。"""
        components = candidate["components"]

        def unique(role: str) -> str:
            names = [key for key, value in components.items() if value["champion_role_code"] == role
                     and value["status"] == "TARGET-LOCKED"]
            if len(names) != 1 or not isinstance(names[0], str):
                raise KnowledgeContractError("embedding_component_selection_invalid")
            return names[0]

        model, runtime = unique("embedding_model"), unique("embedding_runtime")
        policies = candidate["fixed_policies"]
        service = policies["deployment"]["services"]["kb-tei"]
        spec = components[model]
        artifact, params = spec["artifact"], spec["fixed_parameters"]
        serving = components[runtime]["fixed_parameters"]
        dense = policies["retrieval"]["qdrant"]["dense_vector"]
        request = serving["embed_request"]
        options = request["fixed_values"]
        argv = serving["startup_argv"]
        if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
            raise KnowledgeContractError("embedding_service_flags_invalid")
        for flag, expected in (
            ("--model-id", serving["model_id"]), ("--dtype", serving["dtype"]), ("--auto-truncate", "false"),
        ):
            if [x for x in argv if x == flag or x.startswith(flag + "=")] != [flag + "=" + expected]:
                raise KnowledgeContractError("embedding_service_flags_invalid")
        if (policies["chunking"]["tokenizer_component_id"] != model
                or artifact["kind"] != "huggingface_model" or spec["protocol_id"] != "tei_local_embed_v1"
                or set(service["component_ids"]) != {model, runtime} or len(service["mounts"]) != 1
                or service["mounts"][0]["container_target"] != serving["model_id"]
                or serving["model_id"] != "/data/" + model
                or service["mounts"][0]["read_only"] is not True or params["dtype"] != serving["dtype"]
                or params["dimension"] != dense["dimension"] or dense["datatype"] != "float32"
                or "l2_normalization" not in spec["enabled_feature_codes"]
                or params["document_max_tokens"] != serving["served_max_input_tokens"]
                or policies["chunking"]["prose_maximum_tokens"] > params["document_max_tokens"]
                or request["method"] != "POST" or request["path"] != "/embed" or options["truncate"] is not False
                or options["prompt_name"] is not None or options["dimensions"] is not None
                or serving["auto_truncate"] is not False):
            raise KnowledgeContractError("embedding_candidate_bindings_invalid")
        model_files = [item for item in candidate["model_files"].values() if item["component_id"] == model]
        if (not {"embedding_weights", "tokenizer_graph", "tokenizer_runtime_config", "tokenizer_vocabulary"}
                .issubset(item["purpose_code"] for item in model_files)
                or any(item["revision"] != artifact["revision"]
                or item["repository"] != artifact["repository"]
                or item["mount_path"] != model + "/" + item["repository_path"]
                or not re.fullmatch("[0-9a-f]{64}", item["sha256"])
                for item in model_files)):
            raise KnowledgeContractError("embedding_model_files_mismatch")
        return cls(1, model, artifact["repository"], artifact["revision"], runtime, components[runtime]["protocol_id"],
                   params["dimension"], dense["distance"], options["normalize"], params["query_instruction"],
                   params["document_instruction"], params["query_max_tokens"], params["document_max_tokens"],
                   file_index_inputs_digest(candidate))

    def as_document(self) -> dict[str, object]:
        """只导出公开部署参数，不保存任何服务凭据或输入文本。"""
        return asdict(self)


@cache
def packaged_embedding_profile_v1() -> EmbeddingProfileV1:
    """进程内只读取随本次构建发布的配置，避免并发切换在途请求的向量语义。"""
    raw = files("knowledge_base.adapters").joinpath("embedding-profile.json").read_bytes()
    value = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise KnowledgeContractError("embedding_profile_invalid")
    return EmbeddingProfileV1(**value)
