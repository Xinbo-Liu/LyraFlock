"""离线评测固定候选身份；不授予业务选版本、写入或绕过授权的能力。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1

_SCHEMA = "kb.evaluation-target-binding/1"


class EvaluationExecutionPurposeV1(StrEnum):
    """同一隔离执行入口的闭集用途；开发参数不能作为普通查询或版本评测输入。"""

    VERSION_EVALUATION = "version_evaluation"
    CALIBRATION_COLLECT = "calibration_collect"
    CALIBRATION_REPLAY = "calibration_replay"


_FIELDS = frozenset({
    "schema_version", "space_ref", "knowledge_version_ref", "built_access_revision",
    "build_input_digest", "retrieval_manifest_digest", "implementation_artifact_digest",
    "implementation_lock_digest", "evaluation_target_identity_digest",
})


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationTargetBindingV1:
    """九字段固定输入，目标摘要排除自身；真实采用和执行镜像仍必须独立核验。"""

    space_ref: str
    knowledge_version_ref: str
    built_access_revision: int
    build_input_digest: str
    retrieval_manifest_digest: str
    implementation_artifact_digest: str
    implementation_lock_digest: str
    evaluation_target_identity_digest: str

    def __post_init__(self) -> None:
        """拒绝非规范 UUID、布尔整数和自证摘要不一致。"""
        require_uuidv7_v1(self.space_ref, field_name="space_ref")
        require_uuidv7_v1(self.knowledge_version_ref, field_name="knowledge_version_ref")
        if type(self.built_access_revision) is not int or not 1 <= self.built_access_revision < 1 << 64:
            raise KnowledgeContractError("evaluation target access revision invalid")
        for value in (
            self.build_input_digest, self.retrieval_manifest_digest, self.implementation_artifact_digest,
            self.implementation_lock_digest, self.evaluation_target_identity_digest,
        ):
            if not is_sha256_v1(value):
                raise KnowledgeContractError("evaluation target digest invalid")
        expected = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(self._identity())).hexdigest()
        if expected != self.evaluation_target_identity_digest:
            raise KnowledgeContractError("evaluation target identity mismatch")

    def _identity(self) -> dict[str, object]:
        """只投影 owner 登记的八项原输入，不把运行中状态伪装为第四摘要。"""
        return {
            "schema_version": _SCHEMA,
            "space_ref": self.space_ref,
            "knowledge_version_ref": self.knowledge_version_ref,
            "built_access_revision": str(self.built_access_revision),
            "build_input_digest": self.build_input_digest,
            "retrieval_manifest_digest": self.retrieval_manifest_digest,
            "implementation_artifact_digest": self.implementation_artifact_digest,
            "implementation_lock_digest": self.implementation_lock_digest,
        }

    def canonical_bytes(self) -> bytes:
        """导出完整九字段规范对象，完整 uint64 使用十进制字符串。

        返回:
            bytes: 包含目标身份摘要的原规范 UTF-8 字节。
        """
        return canonical_json_bytes_v1({
            **self._identity(), "evaluation_target_identity_digest": self.evaluation_target_identity_digest,
        })

    @classmethod
    def for_build(cls, *, space_ref: str, knowledge_version_ref: str, built_access_revision: int,
                  build_input_digest: str, retrieval_manifest_digest: str,
                  implementation_artifact_digest: str, implementation_lock_digest: str) -> EvaluationTargetBindingV1:
        """用控制库冻结构建及宿主已验证制品组成目标，摘要由本类型计算，不要求调用方重复拼装。"""
        identity = {
            "schema_version": _SCHEMA, "space_ref": space_ref, "knowledge_version_ref": knowledge_version_ref,
            "built_access_revision": str(built_access_revision), "build_input_digest": build_input_digest,
            "retrieval_manifest_digest": retrieval_manifest_digest,
            "implementation_artifact_digest": implementation_artifact_digest,
            "implementation_lock_digest": implementation_lock_digest,
        }
        return cls(space_ref, knowledge_version_ref, built_access_revision, build_input_digest,
                   retrieval_manifest_digest, implementation_artifact_digest, implementation_lock_digest,
                   "sha256:" + hashlib.sha256(canonical_json_bytes_v1(identity)).hexdigest())

    @classmethod
    def from_canonical_bytes(cls, payload: bytes) -> EvaluationTargetBindingV1:
        """只读取闭合集原字节，不替缺件补身份或从目标推断实际镜像。

        参数:
            payload（bytes）表示调用者提交的完整规范目标对象。

        返回:
            EvaluationTargetBindingV1: 类型和自身摘要闭合的固定目标，尚不表示数据库授权成立。
        """
        value = decode_canonical_json_object_v1(payload, field_name="evaluation_target_binding")
        if set(value) != _FIELDS or value.get("schema_version") != _SCHEMA:
            raise KnowledgeContractError("evaluation target fields invalid")
        if any(not isinstance(item, str) for item in value.values()):
            raise KnowledgeContractError("evaluation target field type invalid")
        revision = str(value["built_access_revision"])
        if not revision.isascii() or not revision.isdecimal() or revision.startswith("0") or len(revision) > 20:
            raise KnowledgeContractError("evaluation target revision encoding invalid")
        return cls(
            str(value["space_ref"]), str(value["knowledge_version_ref"]), int(revision),
            str(value["build_input_digest"]), str(value["retrieval_manifest_digest"]),
            str(value["implementation_artifact_digest"]), str(value["implementation_lock_digest"]),
            str(value["evaluation_target_identity_digest"]),
        )
