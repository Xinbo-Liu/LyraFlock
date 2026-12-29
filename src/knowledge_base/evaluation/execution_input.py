"""知识评测的最小执行描述；宿主与应用共用，持久资料和身份配置按原引用读取。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1, EvaluationTargetBindingV1
from knowledge_base.evaluation.dataset_assets import EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1

EVALUATION_INPUT_MAXIMUM_BYTES_V1 = 1_048_576


class EvaluationAuthoritySourceV1(StrEnum):
    """实际运行环境选择访问状态读取者；用途字段不能伪造正式应用身份。"""

    APPLICATION = "application"
    WORKBENCH = "workbench"


@dataclass(frozen=True, slots=True)
class CalibrationSelectionV1:
    """管理入口只选择候选和冻结开发集；完整目标及操作者由权威记录解析。"""

    space_ref: str
    knowledge_version_ref: str
    dataset_ref: str
    definition_digest: str

    def __post_init__(self) -> None:
        """拒绝路径、预制证据、权限快照及不规范引用。"""
        for name in ("space_ref", "knowledge_version_ref", "dataset_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        require_evaluation_digest_v1(self.definition_digest)

    def to_object(self) -> dict[str, object]:
        """原选择在私有控制连接中保持不变。"""
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @classmethod
    def from_object(cls, value: object) -> CalibrationSelectionV1:
        """解析固定四字段，不接受调用者扩展安装参数。"""
        if (not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__)
                or any(not isinstance(item, str) for item in value.values())):
            raise KnowledgeContractError("calibration_selection_invalid")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class EvaluationRunDescriptorV1:
    """本次执行的最小身份，不包含样本、答案、凭据、地址或文件路径。"""

    run_ref: str
    target: EvaluationTargetBindingV1
    dataset_ref: str
    definition_digest: str
    authority_source: EvaluationAuthoritySourceV1
    purpose: EvaluationExecutionPurposeV1 = EvaluationExecutionPurposeV1.VERSION_EVALUATION
    model_binding: TaskModelBinding | None = field(kw_only=True)

    def __post_init__(self) -> None:
        """宿主构造与子进程解析共用字段约束；程序内调用也不能跳过原身份验证。"""
        require_uuidv7_v1(self.run_ref, field_name="run_ref")
        require_uuidv7_v1(self.dataset_ref, field_name="dataset_ref")
        require_evaluation_digest_v1(self.definition_digest)
        if (type(self.target) is not EvaluationTargetBindingV1
                or type(self.authority_source) is not EvaluationAuthoritySourceV1
                or type(self.purpose) is not EvaluationExecutionPurposeV1):
            raise KnowledgeContractError("evaluation_input_identity_invalid")
        if (self.purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION
                and type(self.model_binding) is not TaskModelBinding
                or self.purpose is not EvaluationExecutionPurposeV1.VERSION_EVALUATION
                and self.model_binding is not None):
            raise KnowledgeContractError("evaluation_input_model_binding_invalid")

    def to_object(self) -> dict[str, object]:
        """准备阶段只传实际业务身份；容器开始读 stdin 时才补充宿主观察到的安装事实。"""
        return {
            "run_ref": self.run_ref, "dataset_ref": self.dataset_ref, "definition_digest": self.definition_digest,
            "target_binding": decode_canonical_json_object_v1(self.target.canonical_bytes(), field_name="target"),
            "authority_source": self.authority_source.value,
            "purpose": self.purpose.value,
            "model_binding": None if self.model_binding is None else self.model_binding.to_canonical_object(),
        }

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> EvaluationRunDescriptorV1:
        """宿主准备应答与执行 stdin 共用业务身份解析，不为准备阶段伪造容器安装事实。"""
        if set(value) != {
            "run_ref",
            "target_binding",
            "dataset_ref",
            "definition_digest",
            "authority_source",
            "purpose", "model_binding",
        }:
            raise KnowledgeContractError("evaluation_input_fields_invalid")
        run_ref, dataset_ref, digest = value["run_ref"], value["dataset_ref"], value["definition_digest"]
        source, target = value["authority_source"], value["target_binding"]
        if (not isinstance(run_ref, str) or not isinstance(dataset_ref, str) or not isinstance(digest, str)
                or not isinstance(source, str) or not isinstance(target, dict)):
            raise KnowledgeContractError("evaluation_input_identity_invalid")
        purpose = value["purpose"]
        if (source not in EvaluationAuthoritySourceV1 or not isinstance(purpose, str)
                or purpose not in EvaluationExecutionPurposeV1):
            raise KnowledgeContractError("evaluation_input_authority_source_invalid")
        return cls(run_ref, EvaluationTargetBindingV1.from_canonical_bytes(canonical_json_bytes_v1(target)),
                   dataset_ref, digest, EvaluationAuthoritySourceV1(source), EvaluationExecutionPurposeV1(purpose),
                   model_binding=None if value["model_binding"] is None else
                       TaskModelBinding.from_canonical_object(value["model_binding"]))

    def canonical_bytes(self, *, execution_installation: Mapping[str, object]) -> bytes:
        """只输出小型执行描述与原宿主核验事实；样本和答案不进入 stdin。"""
        raw = canonical_json_bytes_v1({**self.to_object(), "execution_installation": dict(execution_installation)})
        if len(raw) > EVALUATION_INPUT_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("evaluation_input_size_invalid")
        return raw

    def require_definition(self, definition: EvaluationDatasetDefinitionV1) -> None:
        """读取持久清单后核同一空间、资料集及冻结修订，不以最新修订替代原输入。"""
        if (definition.space_ref, definition.dataset_ref, definition.identity_digest) != (
            self.target.space_ref, self.dataset_ref, self.definition_digest,
        ):
            raise KnowledgeContractError("evaluation_input_definition_mismatch")


def parse_evaluation_run_descriptor_v1(raw: bytes) -> EvaluationRunDescriptorV1:
    """读取固定 stdin 小型描述；安装身份由原入口独立核验，正文不从该报文传入。"""
    if type(raw) is not bytes or not 0 < len(raw) <= EVALUATION_INPUT_MAXIMUM_BYTES_V1:
        raise KnowledgeContractError("evaluation_input_size_invalid")
    value = decode_canonical_json_object_v1(raw, field_name="evaluation_execution")
    if set(value) != {"run_ref", "target_binding", "dataset_ref", "definition_digest", "authority_source",
                      "execution_installation", "purpose", "model_binding"}:
        raise KnowledgeContractError("evaluation_input_fields_invalid")
    return EvaluationRunDescriptorV1.from_object({key: item for key, item in value.items()
                                                  if key != "execution_installation"})
