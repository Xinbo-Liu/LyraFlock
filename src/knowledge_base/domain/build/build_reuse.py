"""构建计算复用的固定基准与逐项结果；不携带旧授权结论或可复制的点载荷。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType

from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1, BuildAttemptIdentityV1, DenseVectorV1
from knowledge_base.domain.foundation.canonical import require_sha256_v1
from knowledge_base.domain.foundation.collection_identity import RETRIEVAL_COLLECTION, retrieval_collection_ref
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1


def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise KnowledgeContractError("build_reuse_profile_invalid")
    return value


def file_index_inputs_digest(candidate: Mapping[str, object]) -> str:
    """固定会改变分段、定位、词法点或嵌入结果的输入。变更构建算法时须更换域版本。"""
    policies = _object(candidate["fixed_policies"])
    roles = {"document_parser", "embedding_model", "embedding_runtime", "retrieval_engine"}
    components = {ref: item for ref, raw in _object(candidate["components"]).items()
                  if (item := _object(raw)).get("champion_role_code") in roles}
    if sorted(str(item["champion_role_code"]) for item in components.values()) != sorted(roles):
        raise KnowledgeContractError("build_reuse_profile_invalid")
    materials = {ref: {k: item[k] for k in ("champion_role_code", "artifact", "protocol_id", "fixed_parameters",
                                             "enabled_feature_codes", "disabled_feature_codes")}
                 for ref, item in components.items()}
    files = {}
    for ref, raw in _object(candidate["model_files"]).items():
        artifact = _object(raw)
        if artifact["component_id"] in components:
            files[ref] = [artifact["component_id"], artifact["mount_path"], artifact["sha256"]]
    payload = {"components": materials, "model_files": files, "chunking": policies["chunking"],
               "parser": policies["parser"], "qdrant": _object(policies["retrieval"])["qdrant"]}
    return "sha256:" + sha256(b"knowledge_file_index_inputs/v2\0" + canonical_json_bytes(payload)).hexdigest()


def installed_file_index_profile(baseline: KnowledgeContractBaselineV1) -> bytes:
    """宿主、控制容器与工作器只采用运行记录中已核实的文件索引身份。"""
    if baseline.vector_profile_digest is None:
        raise KnowledgeContractError("build_reuse_profile_invalid")
    return bytes.fromhex(baseline.vector_profile_digest.removeprefix("sha256:"))


@dataclass(frozen=True, slots=True)
class BuildReuseBaseV1:
    """受理后固定的同空间成功版本；引用不形成阻止旧版本清理的外键。"""

    knowledge_version_ref: str
    attempt_ref: str
    collection_ref: str

    def __post_init__(self) -> None:
        """校验基准身份；所属空间由当前尝试再次核对。"""
        require_uuidv7_v1(self.knowledge_version_ref, field_name="reuse.knowledge_version_ref")
        require_uuidv7_v1(self.attempt_ref, field_name="reuse.attempt_ref")
        match = RETRIEVAL_COLLECTION.fullmatch(self.collection_ref) if isinstance(self.collection_ref, str) else None
        if match is None or match["attempt"] != self.attempt_ref.replace("-", ""):
            raise KnowledgeContractError("build_reuse_collection_invalid")

    def require_space(self, space_ref: str) -> None:
        """拒绝跨空间基准，即使调用者提供了有效格式的旧集合。"""
        require_uuidv7_v1(space_ref, field_name="space_ref")
        if self.collection_ref != retrieval_collection_ref(space_ref, self.attempt_ref):
            raise KnowledgeContractError("build_reuse_space_mismatch")

    def to_json_object(self) -> dict[str, object]:
        """只输出固定三个身份字段，不包含正文或权限快照。"""
        return {"knowledge_version_ref": self.knowledge_version_ref,
                "attempt_ref": self.attempt_ref, "collection_ref": self.collection_ref}

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> BuildReuseBaseV1:
        """从数据库或密封任务解析同一基准，拒绝额外字段。"""
        if set(value) != {"knowledge_version_ref", "attempt_ref", "collection_ref"}:
            raise KnowledgeContractError("build_reuse_base_invalid")
        if any(not isinstance(item, str) for item in value.values()):
            raise KnowledgeContractError("build_reuse_base_invalid")
        return cls(str(value["knowledge_version_ref"]), str(value["attempt_ref"]), str(value["collection_ref"]))


@dataclass(frozen=True, slots=True)
class SealedFilePointV1:
    """已冻结文件的物理索引身份及其对应的正文对象。"""

    material_ref: str
    origin_point_ref: str
    base_point_ref: str
    base_digest: str
    published_ref: str
    published_unit_digest: str
    published_relations_digest: str
    content_digest: str
    size_bytes: int

    def __post_init__(self) -> None:
        require_uuidv7_v1(self.material_ref, field_name="material_ref")
        for name in ("origin_point_ref", "base_point_ref", "published_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        for name in ("base_digest", "published_unit_digest", "published_relations_digest"):
            require_sha256_v1(getattr(self, name), field_name=name)
        require_sha256_v1(self.content_digest, field_name="content_digest")
        if type(self.size_bytes) is not int or self.size_bytes <= 0:
            raise KnowledgeContractError("build_sealed_content_size_invalid")


@dataclass(frozen=True, slots=True)
class SealedFileCopyBatchV1:
    """在本次构建的原截止内，从锁定的基准复制至独立候选。"""

    attempt: BuildAttemptIdentityV1
    deadline: AbsoluteBuildDeadlineV1
    base: BuildReuseBaseV1
    points: tuple[SealedFilePointV1, ...]

    def __post_init__(self) -> None:
        self.base.require_space(self.attempt.space_ref)
        if (self.base.attempt_ref == self.attempt.attempt_ref or not 1 <= len(self.points) <= 16
                or any(len({getattr(p, key) for p in self.points}) != len(self.points)
                       for key in ("origin_point_ref", "published_ref", "base_point_ref"))):
            raise KnowledgeContractError("build_sealed_batch_invalid")


class BuildReuseReasonV1(StrEnum):
    """逐项复用决定的有界原因集合，不保存异常文本。"""

    REUSED = "reused"
    NO_BASE = "no_base"
    BASE_UNAVAILABLE = "base_unavailable"
    PROFILE_CHANGED = "profile_changed"
    MATERIAL_CHANGED = "material_changed"
    VECTOR_MISSING = "vector_missing"
    VECTOR_INVALID = "vector_invalid"
    READ_UNAVAILABLE = "read_unavailable"


@dataclass(frozen=True, slots=True)
class BuildVectorReuseResultV1:
    """新证据身份与已核验旧稠密向量的关联；未命中只携带重算原因。"""

    evidence_unit_ref: str
    reason: BuildReuseReasonV1
    vector: DenseVectorV1 | None = None

    def __post_init__(self) -> None:
        """只有通过核验的命中才允许携带向量。"""
        require_uuidv7_v1(self.evidence_unit_ref, field_name="evidence_unit_ref")
        if (type(self.reason) is not BuildReuseReasonV1
                or (self.reason is BuildReuseReasonV1.REUSED and not isinstance(self.vector, DenseVectorV1))
                or (self.reason is not BuildReuseReasonV1.REUSED and self.vector is not None)):
            raise KnowledgeContractError("build_reuse_result_invalid")


@dataclass(frozen=True, slots=True)
class BuildReuseSummaryV1:
    """随已有证据批次提交的计算计数；数据库与批次采纳在同一事务结算。"""

    reused: int
    recomputed: int
    reasons: Mapping[str, int]

    def __post_init__(self) -> None:
        """计数只接受非负整数，重算原因与重算数量必须相符。"""
        if any(type(value) is not int or value < 0 for value in (self.reused, self.recomputed)):
            raise KnowledgeContractError("build_reuse_summary_invalid")
        if (not isinstance(self.reasons, Mapping)
                or any(key not in {item.value for item in BuildReuseReasonV1 if item is not BuildReuseReasonV1.REUSED}
                       or type(value) is not int or value <= 0 for key, value in self.reasons.items())
                or sum(self.reasons.values()) != self.recomputed):
            raise KnowledgeContractError("build_reuse_summary_invalid")
        object.__setattr__(self, "reasons", MappingProxyType(dict(self.reasons)))

    def to_json_object(self) -> dict[str, object]:
        """输出不含素材标识或正文的有界统计。"""
        return {"reused": self.reused, "recomputed": self.recomputed, "reasons": dict(self.reasons)}

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> BuildReuseSummaryV1:
        """严格解析当前操作投影，不接受宽松的数值转换。"""
        if (set(value) != {"reused", "recomputed", "reasons"}
                or type(value["reused"]) is not int or type(value["recomputed"]) is not int
                or not isinstance(value["reasons"], Mapping)):
            raise KnowledgeContractError("build_reuse_summary_invalid")
        return cls(value["reused"], value["recomputed"], value["reasons"])
