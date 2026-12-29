"""金证据实际授权装配的短期结果；来源摘要只绑定原生成验证，不形成业务查询或运行身份。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from agent_contracts.knowledge.evidence import GroundedGenerationInputV1, KnowledgeFinalizationBasisV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan, KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.domain.query.observation import (
    QueryCandidateBusinessIdentityV1,
    QueryObservationEventV1,
    QueryObservationStageV1,
)


@dataclass(frozen=True, slots=True, repr=False)
class GoldPreparationRejectedV1:
    """原装配拒绝及失败前的实际事件，不制造查询返回对象、授权依据或来源结果摘要。"""

    request: KnowledgeQueryRequest
    plan: KnowledgeQueryPlan | None
    reason: KnowledgeResultReason
    events: tuple[QueryObservationEventV1, ...]

    def __post_init__(self) -> None:
        """失败观察仍绑定原请求，保持事件原序且不允许伪造检索排名。"""
        if (type(self.request) is not KnowledgeQueryRequest or type(self.reason) is not KnowledgeResultReason
                or type(self.events) is not tuple or len(self.events) > 32
                or any(type(event) is not QueryObservationEventV1 for event in self.events)):
            raise KnowledgeContractError("gold_rejection_observation_invalid")
        if self.plan is not None:
            self.plan.verify_request(self.request)
        if any(event.stage is QueryObservationStageV1.RANKING_OBSERVED for event in self.events):
            raise KnowledgeContractError("gold_rejection_ranking_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class GoldGenerationPreparationV1:
    """本次原请求、完整非授权依据及真实生成输入；不提供正文序列化或持久化入口。"""

    request: KnowledgeQueryRequest
    generation_input: GroundedGenerationInputV1
    finalization_basis: KnowledgeFinalizationBasisV1
    required_relations_digest: str
    events: tuple[QueryObservationEventV1, ...]
    evidence_identities: tuple[QueryCandidateBusinessIdentityV1, ...]
    source_result_digest: str = field(init=False)

    def __post_init__(self) -> None:
        """只接受完整原绑定及无检索排名，摘要由原生成对象自行计算，不能由调用方代填。"""
        if (type(self.request) is not KnowledgeQueryRequest
                or type(self.generation_input) is not GroundedGenerationInputV1
                or type(self.finalization_basis) is not KnowledgeFinalizationBasisV1
                or not isinstance(self.required_relations_digest, str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", self.required_relations_digest) is None):
            raise KnowledgeContractError("gold_preparation_components_invalid")
        basis, generation = self.finalization_basis, self.generation_input
        basis.query_plan.verify_request(self.request)
        evidence = generation.evidence_bundle.evidence
        if (generation.query_text != self.request.query_text
                or generation.evidence_bundle.query_plan_digest != basis.query_plan.query_plan_digest
                or basis.disambiguation_bindings or len(evidence) != len(basis.content_bindings)
                or basis.checked_material_refs != tuple(sorted({item.material_ref for item in evidence}))):
            raise KnowledgeContractError("gold_preparation_binding_inventory_invalid")
        for item, binding in zip(evidence, basis.content_bindings, strict=True):
            if (item.ranking is not None
                    or (item.evidence_unit_ref, item.material_ref, item.content_digest)
                    != (binding.evidence_unit_ref, binding.material_ref, binding.content_digest)
                    or len(item.content.encode("utf-8"))
                    != binding.byte_range.end_byte_exclusive - binding.byte_range.start_byte):
                raise KnowledgeContractError("gold_preparation_content_binding_invalid")
        if (type(self.events) is not tuple or not 5 <= len(self.events) <= 32
                or any(type(item) is not QueryObservationEventV1 for item in self.events)
                or tuple(binding for event in self.events if event.stage is QueryObservationStageV1.CONTENT_READ
                         for binding in event.content_bindings) != basis.content_bindings
                or any(event.stage is QueryObservationStageV1.RANKING_OBSERVED for event in self.events)):
            raise KnowledgeContractError("gold_preparation_event_inventory_invalid")
        if (type(self.evidence_identities) is not tuple or len(self.evidence_identities) != len(evidence)
                or any(type(item) is not QueryCandidateBusinessIdentityV1 for item in self.evidence_identities)):
            raise KnowledgeContractError("gold_preparation_observation_inventory_invalid")
        for observed, item in zip(self.evidence_identities, evidence, strict=True):
            # 目录时效边界保留原值；装包的短期有效截止不能反写为标准证据的业务身份。
            if (observed.space_ref != basis.query_plan.space_ref
                    or (observed.source_ref, observed.source_version_ref, observed.material_ref,
                        observed.locator, observed.content_identity_digest,
                        observed.business_time.business_effective_at, observed.business_time.business_timezone)
                    != (item.source_ref, item.source_version_ref, item.material_ref, item.locator,
                        item.content_digest, item.business_time.business_effective_at,
                        item.business_time.business_timezone)):
                raise KnowledgeContractError("gold_preparation_observation_binding_invalid")
        original = {
            "schema_version": 1, "result_kind": "authorized_gold_generation",
            "request_ref": self.request.request_ref,
            "query_plan_digest": basis.query_plan.query_plan_digest,
            "required_relations_digest": self.required_relations_digest,
            "generation_input": decode_canonical_json_object_v1(
                generation.canonical_bytes(), field_name="gold_generation_input",
            ),
        }
        object.__setattr__(self, "source_result_digest", "sha256:" + hashlib.sha256(
            canonical_json_bytes_v1(original),
        ).hexdigest())
