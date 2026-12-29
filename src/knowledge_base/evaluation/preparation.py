"""评测拟稿的固定受理身份；后台只保存准备描述与结果，状态归原操作记录。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1

EVALUATION_PREPARATION_COMMAND_V1 = "evaluation_dataset.prepare.v1"
DEFAULT_DRAFT_SAMPLES_PER_SOURCE_V1 = 3


@dataclass(frozen=True, slots=True)
class EvaluationPreparationRequestV1:
    """冻结原资料版本及草稿前驱；不包含正文、权限快照、模型结果或浏览器凭据。"""

    operation_ref: str
    space_ref: str
    dataset_ref: str
    organization_context_ref: str
    created_by: str
    created_by_identity_source: Literal["workbench"] = field(kw_only=True)
    predecessor_digest: str | None
    source_version_refs: tuple[str, ...]
    maximum_samples_per_source: int = DEFAULT_DRAFT_SAMPLES_PER_SOURCE_V1
    data_basis: Literal["real", "synthetic"] = "real"
    dataset_role: Literal["internal_development", "version_evaluation"] = "version_evaluation"

    def __post_init__(self) -> None:
        for value in (self.operation_ref, self.space_ref, self.dataset_ref, *self.source_version_refs):
            require_uuidv7_v1(value, field_name="evaluation_preparation_reference")
        identity_source: object = self.created_by_identity_source
        if (
            not self.source_version_refs
            or tuple(sorted(set(self.source_version_refs))) != self.source_version_refs
            or type(self.maximum_samples_per_source) is not int
            or not 1 <= self.maximum_samples_per_source <= 50
            or self.data_basis not in {"real", "synthetic"}
            or self.dataset_role not in {"internal_development", "version_evaluation"}
            or self.dataset_role == "internal_development" and self.predecessor_digest is not None
            or not self.organization_context_ref
            or not self.created_by
            or type(identity_source) is not str
            or identity_source not in {"workbench"}
        ):
            raise KnowledgeContractError("evaluation_preparation_input_invalid")
        if self.predecessor_digest is not None:
            require_evaluation_digest_v1(self.predecessor_digest)
        if len(self.canonical_bytes) > 65536:
            raise KnowledgeContractError("evaluation_preparation_input_too_large")

    @property
    def canonical_bytes(self) -> bytes:
        """重传必须保留同一操作、成员与前驱，不依据最新空间状态重写输入。"""
        value = asdict(self)
        value["source_version_refs"] = list(self.source_version_refs)
        return canonical_json_bytes_v1({"command_type": EVALUATION_PREPARATION_COMMAND_V1, **value})

    @property
    def request_digest(self) -> bytes:
        """操作关联与知识受理使用同一规范请求摘要。"""
        return sha256(self.canonical_bytes).digest()

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> EvaluationPreparationRequestV1:
        """只接受固定字段和原始规范字节，拒绝任意命令或可执行输入。"""
        if not 0 < len(raw) <= 65536:
            raise KnowledgeContractError("evaluation_preparation_input_too_large")
        value = dict(decode_canonical_json_object_v1(raw, field_name="evaluation_preparation"))
        if (
            set(value) != set(cls.__dataclass_fields__) | {"command_type"}
            or value.pop("command_type") != EVALUATION_PREPARATION_COMMAND_V1
        ):
            raise KnowledgeContractError("evaluation_preparation_input_invalid")
        operation_ref = value["operation_ref"]
        space_ref = value["space_ref"]
        dataset_ref = value["dataset_ref"]
        organization_context_ref = value["organization_context_ref"]
        created_by = value["created_by"]
        created_by_identity_source = value["created_by_identity_source"]
        predecessor_digest = value["predecessor_digest"]
        versions = value["source_version_refs"]
        maximum_samples_per_source = value["maximum_samples_per_source"]
        raw_data_basis = value["data_basis"]
        raw_dataset_role = value["dataset_role"]
        if (
            not isinstance(operation_ref, str)
            or not isinstance(space_ref, str)
            or not isinstance(dataset_ref, str)
            or not isinstance(organization_context_ref, str)
            or not isinstance(created_by, str)
            or type(created_by_identity_source) is not str
            or (predecessor_digest is not None and not isinstance(predecessor_digest, str))
            or not isinstance(versions, list)
            or any(not isinstance(version, str) for version in versions)
            or not isinstance(maximum_samples_per_source, int)
            or isinstance(maximum_samples_per_source, bool)
        ):
            raise KnowledgeContractError("evaluation_preparation_input_invalid")
        data_basis: Literal["real", "synthetic"]
        if raw_data_basis == "real":
            data_basis = "real"
        elif raw_data_basis == "synthetic":
            data_basis = "synthetic"
        else:
            raise KnowledgeContractError("evaluation_preparation_input_invalid")
        if raw_dataset_role == "internal_development":
            dataset_role: Literal["internal_development", "version_evaluation"] = "internal_development"
        elif raw_dataset_role == "version_evaluation":
            dataset_role = "version_evaluation"
        else:
            raise KnowledgeContractError("evaluation_preparation_input_invalid")
        verified_identity_source: Literal["workbench"]
        if created_by_identity_source == "workbench":
            verified_identity_source = "workbench"
        else:
            raise KnowledgeContractError("evaluation_preparation_input_invalid")
        result = cls(
            operation_ref=operation_ref,
            space_ref=space_ref,
            dataset_ref=dataset_ref,
            organization_context_ref=organization_context_ref,
            created_by=created_by,
            created_by_identity_source=verified_identity_source,
            predecessor_digest=predecessor_digest,
            source_version_refs=tuple(versions),
            maximum_samples_per_source=maximum_samples_per_source,
            data_basis=data_basis,
            dataset_role=dataset_role,
        )
        if result.canonical_bytes != raw:
            raise KnowledgeContractError("evaluation_preparation_input_noncanonical")
        return result


@dataclass(frozen=True, slots=True)
class EvaluationPreparationClaimV1:
    """原操作独占执行期间的输入；接受时间来自数据库，进程重启不能重造形成时间。"""

    request: EvaluationPreparationRequestV1
    accepted_at: datetime
    prepared_result: EvaluationPreparationResultV1 | None = None


def _preparation_result_count_v1(value: object) -> int:
    """把规范 JSON 数量字段收窄为非负整数，布尔值不得借 int 子类关系通过。"""

    if type(value) is not int or value < 0:
        raise KnowledgeContractError("evaluation_preparation_result_invalid")
    return value


@dataclass(frozen=True, slots=True)
class EvaluationPreparationResultV1:
    """拟稿范围与未覆盖材料的实际计数，不声称标准事实或整个文件已通过验证。"""

    definition_digest: str
    new_sample_count: int
    retained_sample_count: int
    unselected_material_count: int
    non_retrievable_count: int

    def __post_init__(self) -> None:
        require_evaluation_digest_v1(self.definition_digest)
        for value in (
            self.new_sample_count,
            self.retained_sample_count,
            self.unselected_material_count,
            self.non_retrievable_count,
        ):
            if type(value) is not int or value < 0:
                raise KnowledgeContractError("evaluation_preparation_result_invalid")

    @property
    def canonical_bytes(self) -> bytes:
        """结果只包含引用和数量，操作详情不得借此携带样本正文。"""
        return canonical_json_bytes_v1(asdict(self))

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> EvaluationPreparationResultV1:
        """从规范结果字节恢复固定字段，并在构造前完成静态可见的运行时类型收窄。"""

        if not 0 < len(raw) <= 65536:
            raise KnowledgeContractError("evaluation_preparation_result_invalid")
        value = dict(decode_canonical_json_object_v1(raw, field_name="evaluation_preparation_result"))
        if set(value) != set(cls.__dataclass_fields__):
            raise KnowledgeContractError("evaluation_preparation_result_invalid")
        definition_digest = value["definition_digest"]
        new_sample_count = _preparation_result_count_v1(value["new_sample_count"])
        retained_sample_count = _preparation_result_count_v1(value["retained_sample_count"])
        unselected_material_count = _preparation_result_count_v1(value["unselected_material_count"])
        non_retrievable_count = _preparation_result_count_v1(value["non_retrievable_count"])
        if not isinstance(definition_digest, str):
            raise KnowledgeContractError("evaluation_preparation_result_invalid")
        result = cls(
            definition_digest=definition_digest,
            new_sample_count=new_sample_count,
            retained_sample_count=retained_sample_count,
            unselected_material_count=unselected_material_count,
            non_retrievable_count=non_retrievable_count,
        )
        if result.canonical_bytes != raw:
            raise KnowledgeContractError("evaluation_preparation_result_noncanonical")
        return result


def preparation_reference_v1(operation_ref: str, ordinal: int) -> str:
    """保留原操作的 UUIDv7 时间部分，序号稳定派生候选引用，重启不会制造另一批对象。"""
    original = UUID(require_uuidv7_v1(operation_ref, field_name="operation_ref"))
    if type(ordinal) is not int or ordinal < 0:
        raise KnowledgeContractError("evaluation_preparation_ordinal_invalid")
    raw = bytearray(original.bytes[:6] + sha256(original.bytes + str(ordinal).encode("ascii")).digest()[:10])
    raw[6], raw[8] = (raw[6] & 15) | 112, (raw[8] & 63) | 128
    return str(UUID(bytes=bytes(raw)))
