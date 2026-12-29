"""文件库评测集的草稿读取、逐题修改和操作者确认，正文与普通目录分开授权。"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field, JsonValue, field_validator, model_validator

from agent_contracts.knowledge.primitives import KnowledgeContractError, decode_canonical_json_object_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.table_reading import readable_material_text_v1
from app.schemas.common import StrictSchema
from business_workbench.content_access import ContentAccess, content_binding_digest
from business_workbench.control.evaluation import (
    CurrentOperator,
    EvaluationManagement,
    _evaluation_errors,
    _location,
)
from business_workbench.http_types import ContentDigest, Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
)
from knowledge_base.application.evaluation_definitions import (
    add_development_positive_sample,
    add_development_refusal_sample,
    confirm_evaluation_definition,
    exclude_development_evaluation_samples,
    require_evaluation_sample_reference,
    revise_evaluation_sample,
)
from knowledge_base.application.evaluation_definitions import (
    create_internal_development_draft as prepare_internal_development_draft,
)
from knowledge_base.application.evaluation_sources import read_evaluation_source_evidence
from knowledge_base.evaluation.dataset import read_evaluation_evidence_observation_v1, read_evaluation_manifest_v1
from knowledge_base.evaluation.dataset_assets import EvaluationObjectKindV1
from knowledge_base.evaluation.numeric import EvaluationNumericTupleV1
from knowledge_base.evaluation.policy import EvaluationQueryComplexityV1
from knowledge_base.ports.evaluation_storage import EVALUATION_RECORD_PAGE_SIZE_V1, EvaluationDefinitionStateV1


class EvaluationDefinitionState(StrictSchema):
    """同一次目录读取的草稿和确认事实；内容齐全不代表操作者已确认。"""

    dataset_ref: Uuid7
    dataset_role: Literal["internal_development", "version_evaluation"]
    data_basis: Literal["real", "synthetic"]
    definition_digest: ContentDigest
    predecessor_digest: ContentDigest | None
    current_definition_digest: ContentDigest | None
    current_draft_digest: ContentDigest | None
    created_by: str
    created_at: datetime
    confirmed_by: str | None
    confirmed_at: datetime | None
    content_ready: bool
    sample_count: int
    sample_refs: list[Uuid7] = Field(max_length=EVALUATION_RECORD_PAGE_SIZE_V1)
    source_version_refs: list[Uuid7] = Field(min_length=1, max_length=1000)
    next_after_ref: Uuid7 | None


class EvaluationStandardClaim(StrictSchema):
    """标准事实保留原证据与数值关联，不能靠修改说明文字替换结构化数值口径。"""

    claim_ref: Uuid7
    text: str = Field(min_length=1, max_length=65536)
    evidence_atom_refs: list[Uuid7]
    numeric_tuple_ordinals: list[int]


def _decimal_input(value: str) -> str:
    """输入允许尾零，按原十进制值规范化；不转浮点或按默认精度舍入。"""
    if re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value.strip()) is None:
        raise ValueError("evaluation_numeric_decimal_invalid")
    number = Decimal(value)
    if number == 0:
        return "0"
    rendered = format(number, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


class EvaluationAbsoluteTolerance(StrictSchema):
    """标准确认时确定绝对误差，执行结果不能反向修改容差。"""

    kind: Literal["absolute_decimal"]
    maximum_absolute_error: str = Field(min_length=1, max_length=128)

    _normalize = field_validator("maximum_absolute_error")(_decimal_input)


class EvaluationNumericStandard(StrictSchema):
    """数值以文本十进制保存；期间和限定条件保留原业务表示，不用浮点重写。"""

    entity_ref: str | None = Field(min_length=1, max_length=1024)
    metric_ref: str | None = Field(min_length=1, max_length=1024)
    value_decimal: str = Field(min_length=1, max_length=128)
    unit_ref: str | None = Field(min_length=1, max_length=128)
    scale: str = Field(min_length=1, max_length=128)
    currency: str | None = Field(pattern=r"^[A-Z]{3}$")
    period_or_as_of: str | dict[str, JsonValue] | None
    qualifier: dict[str, JsonValue] | None
    tolerance_policy: Literal["exact"] | EvaluationAbsoluteTolerance
    evidence_atom_refs: list[Uuid7] = Field(min_length=1, max_length=1024)

    _normalize = field_validator("value_decimal", "scale")(_decimal_input)


class EvaluationSampleDetail(ContentAccess):
    """单题正文按当前资料权限读取，客户端必须按最早失效时间清除。"""

    dataset_ref: Uuid7
    definition_digest: ContentDigest
    sample_ref: Uuid7
    query_text: str
    selected_source_refs: list[Uuid7]
    claims: list[EvaluationStandardClaim]
    numeric_tuples: list[EvaluationNumericStandard]
    query_route: KnowledgeQueryRoute
    query_complexity: list[EvaluationQueryComplexityV1]
    source_version_refs: list[Uuid7]
    evidence_atom_refs: list[Uuid7]
    expected_retrieval_status: str
    expected_retrieval_reason_code: str
    expected_answer_status: str
    expected_answer_reason_code: str
    axis_codes: list[str]
    cohort_codes: list[str]


class EvaluationClaimEdit(StrictSchema):
    """事实文字和数值关联共同修改，证据来源不能被请求替换。"""

    claim_ref: Uuid7
    text: str = Field(min_length=1, max_length=65536)
    numeric_tuple_ordinals: list[int] = Field(max_length=1024)


class EvaluationSampleEvidence(ContentAccess):
    """原文来自当前可读材料的完整分段，保留标准位置及来源版本。"""

    dataset_ref: Uuid7
    definition_digest: ContentDigest
    sample_ref: Uuid7
    evidence_atom_ref: Uuid7
    source_version_ref: Uuid7
    material_ref: Uuid7
    location: str
    content: str
    content_shape: Literal["prose", "table"]


class EvaluationSampleEditRequest(StrictSchema):
    """原修订与修改内容共同确定新身份；同一请求重传不再次生成版本。"""

    definition_digest: ContentDigest
    query_text: str = Field(min_length=1, max_length=8192)
    claims: list[EvaluationClaimEdit] = Field(max_length=1024)
    numeric_tuples: list[EvaluationNumericStandard] = Field(max_length=1024)
    query_route: KnowledgeQueryRoute
    query_complexity: list[EvaluationQueryComplexityV1] = Field(min_length=1, max_length=4)


class EvaluationDefinitionConfirmation(StrictSchema):
    """只确认操作者实际看到的内容身份，不默认选择新的草稿。"""

    definition_digest: ContentDigest


class InternalDevelopmentDraftRequest(StrictSchema):
    """新建开发校准集；来源、账户、标准原文均由当前工作台重新核验。"""

    request_ref: Uuid7
    dataset_ref: Uuid7
    source_version_refs: list[Uuid7] = Field(min_length=1, max_length=3)
    data_basis: Literal["real", "synthetic"]

    @field_validator("source_version_refs")
    @classmethod
    def ordered_sources(cls, value: list[str]) -> list[str]:
        """来源集合由请求固定；重复或乱序须由调用者修正，不能静默改变幂等身份。"""
        if value != sorted(set(value)):
            raise ValueError("请按引用排序并去重后提交开发校准资料。")
        return value


class DevelopmentRefusalSampleRequest(StrictSchema):
    """只提交待核问题和已在草稿中的来源；状态、权限及拒答标准由服务端形成。"""

    definition_digest: ContentDigest
    sample_ref: Uuid7
    case_kind: Literal["no_answer", "source_ambiguity"]
    query_text: str = Field(min_length=1, max_length=8192)
    source_version_refs: list[Uuid7] = Field(min_length=1, max_length=2)
    retrieval_evidence_atom_refs: list[Uuid7] = Field(max_length=1)

    @field_validator("source_version_refs")
    @classmethod
    def ordered_sources(cls, value: list[str]) -> list[str]:
        """拒绝无答案或来源歧义样本的重复、乱序来源，保持原请求身份。"""
        if value != sorted(set(value)):
            raise ValueError("请按引用排序并去重后提交资料来源。")
        return value


class DevelopmentPositiveEvidenceSelection(StrictSchema):
    """操作者选原材料中的完整片段；服务端重新授权、分段并形成原子。"""

    evidence_atom_ref: Uuid7
    material_ref: Uuid7
    exact_text: str = Field(min_length=1, max_length=65536)


class DevelopmentPositiveClaim(StrictSchema):
    """操作者核实的事实及全部证据关联；不接受任意状态或禁止证据。"""

    claim_ref: Uuid7
    text: str = Field(min_length=1, max_length=65536)
    evidence_atom_refs: list[Uuid7] = Field(min_length=1, max_length=3)
    numeric_tuple_ordinals: list[int] = Field(max_length=20)


class DevelopmentPositiveSampleRequest(StrictSchema):
    """补充待确认的正例；选定原文须由服务端重读核验，状态、权限与定位不由请求指定。"""

    definition_digest: ContentDigest
    sample_ref: Uuid7
    source_version_ref: Uuid7
    query_text: str = Field(min_length=1, max_length=8192)
    existing_evidence_atom_refs: list[Uuid7] = Field(max_length=3)
    new_evidence: list[DevelopmentPositiveEvidenceSelection] = Field(max_length=3)
    claims: list[DevelopmentPositiveClaim] = Field(min_length=1, max_length=3)
    numeric_tuples: list[EvaluationNumericStandard] = Field(max_length=20)
    query_route: KnowledgeQueryRoute
    query_complexity: list[EvaluationQueryComplexityV1] = Field(min_length=1, max_length=4)

    @field_validator("existing_evidence_atom_refs")
    @classmethod
    def ordered_atoms(cls, value: list[str]) -> list[str]:
        """重试请求保留同一有序原子集合。"""
        if value != sorted(set(value)):
            raise ValueError("请按引用排序并去重后提交现有证据原子。")
        return value

    @model_validator(mode="after")
    def bounded_evidence(self) -> DevelopmentPositiveSampleRequest:
        """请求只补一个有界证据包，引用不能互相重用。"""
        refs = [*self.existing_evidence_atom_refs, *(item.evidence_atom_ref for item in self.new_evidence)]
        if not refs or len(refs) > 3 or len(refs) != len(set(refs)) or self.sample_ref in refs:
            raise ValueError("正例须选择 1 至 3 个互异证据原子。")
        return self


class EvaluationSampleExclusionRequest(StrictSchema):
    """一次排除开发校准草稿中经操作者判定不适用的题目。"""

    definition_digest: ContentDigest
    sample_refs: list[Uuid7] = Field(min_length=1, max_length=EVALUATION_RECORD_PAGE_SIZE_V1)

    @field_validator("sample_refs")
    @classmethod
    def ordered_samples(cls, value: list[str]) -> list[str]:
        """保持审阅结果与请求身份一致，重复或乱序由调用者明确修正。"""
        if value != sorted(set(value)):
            raise ValueError("请按引用排序并去重后提交要排除的评测题目。")
        return value


def _state(value: EvaluationDefinitionStateV1, after: str | None = None) -> EvaluationDefinitionState:
    """分页仅切分样本引用，修订和确认事实仍是同一个不可变定义。"""
    samples = [item.object_ref for item in value.definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE]
    selected = [ref for ref in samples if after is None or ref > after][: EVALUATION_RECORD_PAGE_SIZE_V1 + 1]
    page = selected[:EVALUATION_RECORD_PAGE_SIZE_V1]
    manifest = read_evaluation_manifest_v1(value.definition.manifest_canonical_bytes)
    dataset_role: Literal["internal_development", "version_evaluation"]
    if manifest["dataset_role"] == "internal_development":
        dataset_role = "internal_development"
    elif manifest["dataset_role"] == "version_evaluation":
        dataset_role = "version_evaluation"
    else:
        raise KnowledgeContractError("evaluation_manifest_identity_invalid")
    raw_data_basis = manifest["data_basis"]
    data_basis: Literal["real", "synthetic"]
    if raw_data_basis == "real":
        data_basis = "real"
    elif raw_data_basis == "synthetic":
        data_basis = "synthetic"
    else:
        raise KnowledgeContractError("evaluation_manifest_identity_invalid")
    return EvaluationDefinitionState(
        data_basis=data_basis,
        dataset_role=dataset_role,
        dataset_ref=value.definition.dataset_ref,
        definition_digest=value.definition.identity_digest,
        predecessor_digest=value.predecessor_digest,
        current_definition_digest=value.current_definition_digest,
        current_draft_digest=value.current_draft_digest,
        created_by=value.created_by,
        created_at=value.created_at,
        confirmed_by=value.confirmed_by,
        confirmed_at=value.published_at,
        content_ready=value.content_ready,
        sample_count=len(samples),
        sample_refs=page,
        source_version_refs=sorted({item.source_version_ref for item in value.definition.source_preparations}),
        next_after_ref=page[-1] if len(selected) > len(page) else None,
    )


class EvaluationDefinitionManagement:
    """协调评测定义与正文用例；读取按资料授权，写入核对空间管理资格，HTTP 不持有评测仓储。"""

    def __init__(self, management: EvaluationManagement) -> None:
        """复用评测来源读取与当前授权配置，不创建第二个运行时。"""
        self._management = management

    async def create_internal_development_draft(
        self, space_ref: Uuid7, body: InternalDevelopmentDraftRequest, *, current: CurrentOperator
    ) -> EvaluationDefinitionState:
        """按原请求创建或续传开发校准草稿，保存前重核操作者和资料权限。"""
        with _evaluation_errors():
            return _state(
                await prepare_internal_development_draft(
                    request_ref=body.request_ref,
                    space_ref=space_ref,
                    dataset_ref=body.dataset_ref,
                    source_version_refs=tuple(body.source_version_refs),
                    data_basis=body.data_basis,
                    definitions=self._management.definitions,
                    catalog=self._management.sources,
                    current=current,
                    utc_now=self._management.utc_now,
                    segments=self._management.segments,
                )
            )

    async def add_development_refusal(
        self, space_ref: Uuid7, dataset_ref: Uuid7, body: DevelopmentRefusalSampleRequest, *, current: CurrentOperator
    ) -> EvaluationDefinitionState:
        """向未确认的开发校准草稿追加无答案或来源歧义负例，提交前复核原修订。"""
        with _evaluation_errors():
            return _state(
                await add_development_refusal_sample(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    definition_digest=body.definition_digest,
                    sample_ref=body.sample_ref,
                    query_text=body.query_text,
                    case_kind=body.case_kind,
                    source_version_refs=tuple(body.source_version_refs),
                    retrieval_evidence_atom_refs=tuple(body.retrieval_evidence_atom_refs),
                    definitions=self._management.definitions,
                    catalog=self._management.sources,
                    current=current,
                    utc_now=self._management.utc_now,
                )
            )

    async def add_development_positive(
        self, space_ref: Uuid7, dataset_ref: Uuid7, body: DevelopmentPositiveSampleRequest, *, current: CurrentOperator
    ) -> EvaluationDefinitionState:
        """读取并核验所选证据，向未确认的开发校准草稿追加正例。"""
        with _evaluation_errors():
            return _state(
                await add_development_positive_sample(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    definition_digest=body.definition_digest,
                    sample_ref=body.sample_ref,
                    query_text=body.query_text,
                    source_version_ref=body.source_version_ref,
                    existing_evidence_atom_refs=tuple(body.existing_evidence_atom_refs),
                    new_evidence=tuple(
                        (item.evidence_atom_ref, item.material_ref, item.exact_text) for item in body.new_evidence
                    ),
                    claims=tuple(
                        {
                            "claim_ref": item.claim_ref,
                            "normalized_claim": item.text,
                            "required_evidence_atom_refs": item.evidence_atom_refs,
                            "numeric_tuple_ordinals": item.numeric_tuple_ordinals,
                        }
                        for item in body.claims
                    ),
                    numeric_tuples=tuple(EvaluationNumericTupleV1(item.model_dump()) for item in body.numeric_tuples),
                    query_route=body.query_route,
                    query_complexity=tuple(body.query_complexity),
                    definitions=self._management.definitions,
                    catalog=self._management.sources,
                    current=current,
                    utc_now=self._management.utc_now,
                    segments=self._management.segments,
                )
            )

    async def definition_state(
        self,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        definition_digest: ContentDigest | None = None,
        after_ref: Uuid7 | None = None,
        *,
        current: CurrentOperator,
    ) -> EvaluationDefinitionState:
        """按当前空间范围读取定义修订、确认状态和样本引用分页。"""
        with _evaluation_errors():
            actor = await current()
            scope = await self._management.sources.scope(
                space_ref=space_ref, organization_context_ref=actor.organization_context_ref,
                effective_scope_refs=actor.effective_scope_refs,
            )
            if definition_digest is None:
                state = await self._management.definitions.read_current(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    organization_context_ref=scope.organization_context_ref or actor.organization_context_ref,
                )
            else:
                state = await self._management.definitions.read_state(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    organization_context_ref=scope.organization_context_ref or actor.organization_context_ref,
                    definition_digest=definition_digest,
                )
            if state is None:
                raise KnowledgeManagementError("evaluation_definition_missing", 404)
            return _state(state, after_ref)

    async def sample_detail(
        self,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        definition_digest: ContentDigest,
        *,
        current: CurrentOperator,
    ) -> EvaluationSampleDetail:
        """按指定定义读取单题问题和标准，返回当前授权期限与内容绑定。"""
        with _evaluation_errors():
            actor = await current()
            scope = await self._management.sources.scope(
                space_ref=space_ref, organization_context_ref=actor.organization_context_ref,
                effective_scope_refs=actor.effective_scope_refs,
            )
            definition = await self._management.definitions.read_definition(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                organization_context_ref=scope.organization_context_ref or actor.organization_context_ref,
                definition_digest=definition_digest,
            )
            reference = require_evaluation_sample_reference(definition, sample_ref)
            content = await self._management.definitions.read_content(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                definition_digest=definition_digest,
                reference=reference,
                actor=await current(),
            )
            now = self._management.utc_now()
            if content.access_expires_at <= now:
                raise KnowledgeContractError("evaluation_object_access_unavailable")
            sample = decode_canonical_json_object_v1(content.canonical_bytes, field_name="evaluation_sample")
            claims, cohorts, evidence = sample["claims"], sample["cohort_codes"], sample["relevance_grades"]
            scope_binding = sample.get("scope_binding")
            if (
                not isinstance(claims, list)
                or any(not isinstance(item, dict) for item in claims)
                or not isinstance(cohorts, list)
                or not isinstance(evidence, dict)
                or not isinstance(scope_binding, dict)
                or not isinstance(scope_binding.get("selected_source_refs"), list)
            ):
                raise KnowledgeContractError("evaluation_sample_edit_invalid")
            return EvaluationSampleDetail.model_validate(
                {
                    "dataset_ref": dataset_ref,
                    "definition_digest": definition_digest,
                    "sample_ref": sample_ref,
                    "query_text": sample["query_text"],
                    "expected_retrieval_status": sample["expected_retrieval_status"],
                    "expected_retrieval_reason_code": sample["expected_retrieval_reason_code"],
                    "expected_answer_status": sample["expected_answer_status"],
                    "expected_answer_reason_code": sample["expected_answer_reason_code"],
                    "selected_source_refs": scope_binding["selected_source_refs"],
                    "axis_codes": sample["axis_codes"],
                    "cohort_codes": sample["cohort_codes"],
                    "numeric_tuples": sample["numeric_tuples"],
                    "query_route": sample["expected_route"],
                    "query_complexity": [
                        str(code).partition(":")[2] for code in cohorts if str(code).startswith("query_complexity:")
                    ],
                    "source_version_refs": reference.source_version_refs,
                    "evidence_atom_refs": sorted(evidence),
                    "claims": [
                        {
                            "claim_ref": claim["claim_ref"],
                            "text": claim["normalized_claim"],
                            "evidence_atom_refs": claim["required_evidence_atom_refs"],
                            "numeric_tuple_ordinals": claim["numeric_tuple_ordinals"],
                        }
                        for claim in claims
                    ],
                    "access_revision": str(content.access_revision),
                    "checked_at": now,
                    "expires_at": content.access_expires_at,
                    "content_binding_digest": content_binding_digest(
                        "evaluation_sample",
                        space_ref,
                        dataset_ref,
                        definition_digest,
                        sample_ref,
                        reference.content_digest,
                    ),
                }
            )

    async def sample_evidence(
        self,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        evidence_atom_ref: Uuid7,
        definition_digest: ContentDigest,
        *,
        current: CurrentOperator,
    ) -> EvaluationSampleEvidence:
        """沿题目中的证据引用重读原文，并复核题目权限及最早失效时间。"""
        with _evaluation_errors():
            actor = await current()
            scope = await self._management.sources.scope(
                space_ref=space_ref, organization_context_ref=actor.organization_context_ref,
                effective_scope_refs=actor.effective_scope_refs,
            )
            definition = await self._management.definitions.read_definition(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                organization_context_ref=scope.organization_context_ref or actor.organization_context_ref,
                definition_digest=definition_digest,
            )
            sample_ref_value = require_evaluation_sample_reference(definition, sample_ref)
            content = await self._management.definitions.read_content(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                definition_digest=definition_digest,
                reference=sample_ref_value,
                actor=await current(),
            )
            sample = decode_canonical_json_object_v1(content.canonical_bytes, field_name="evaluation_sample")
            grades = sample["relevance_grades"]
            atom = next(
                (
                    item
                    for item in definition.objects
                    if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM and item.object_ref == evidence_atom_ref
                ),
                None,
            )
            if atom is None or not isinstance(grades, dict) or evidence_atom_ref not in grades:
                raise KnowledgeManagementError("evaluation_sample_unavailable", 404)
            stored = await self._management.definitions.read_content(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                definition_digest=definition_digest,
                reference=atom,
                actor=await current(),
            )
            raw = decode_canonical_json_object_v1(stored.canonical_bytes, field_name="evaluation_evidence")
            expected = read_evaluation_evidence_observation_v1(raw)
            manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
            raw_role = manifest["dataset_role"]
            if raw_role == "internal_development":
                dataset_role: Literal["internal_development", "version_evaluation"] = "internal_development"
            elif raw_role == "version_evaluation":
                dataset_role = "version_evaluation"
            else:
                raise KnowledgeContractError("evaluation_manifest_identity_invalid")
            actual, expiry = await read_evaluation_source_evidence(
                expected,
                catalog=self._management.sources,
                scope=scope,
                current=current,
                utc_now=self._management.utc_now,
                dataset_role=dataset_role,
                segments=self._management.segments,
            )
            access = await self._management.definitions.authorize_content(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                definition_digest=definition_digest,
                kind=EvaluationObjectKindV1.SAMPLE,
                object_ref=sample_ref,
                actor=await current(),
            )
            expiry = min(expiry, access.access_expires_at)
            if expiry <= self._management.utc_now() or access.content_digest != sample_ref_value.content_digest:
                raise KnowledgeContractError("evaluation_object_access_unavailable")
            return EvaluationSampleEvidence(
                dataset_ref=dataset_ref,
                definition_digest=definition_digest,
                sample_ref=sample_ref,
                evidence_atom_ref=evidence_atom_ref,
                source_version_ref=expected.source_version_ref,
                material_ref=expected.material_ref,
                location=_location(dict(raw)),
                content=(readable_material_text_v1(actual.content)
                         if actual.content_shape == "table" else actual.content),
                content_shape=actual.content_shape,
                access_revision=str(access.access_revision),
                checked_at=self._management.utc_now(),
                expires_at=expiry,
                content_binding_digest=content_binding_digest(
                    "evaluation_sample",
                    space_ref,
                    dataset_ref,
                    definition_digest,
                    sample_ref,
                    sample_ref_value.content_digest,
                ),
            )

    async def sample_access(
        self,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        definition_digest: ContentDigest,
        *,
        current: CurrentOperator,
    ) -> ContentAccess:
        """复核指定题目的读取权限，返回访问修订、有效期和内容绑定。"""
        with _evaluation_errors():
            access = await self._management.definitions.authorize_content(
                space_ref=space_ref,
                dataset_ref=dataset_ref,
                definition_digest=definition_digest,
                kind=EvaluationObjectKindV1.SAMPLE,
                object_ref=sample_ref,
                actor=await current(),
            )
            if access.access_expires_at <= self._management.utc_now():
                raise KnowledgeContractError("evaluation_object_access_unavailable")
            return ContentAccess(
                content_binding_digest=content_binding_digest(
                    "evaluation_sample", space_ref, dataset_ref, definition_digest, sample_ref, access.content_digest
                ),
                access_revision=str(access.access_revision),
                checked_at=self._management.utc_now(),
                expires_at=access.access_expires_at,
            )

    async def edit_sample(
        self,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        body: EvaluationSampleEditRequest,
        *,
        current: CurrentOperator,
    ) -> EvaluationDefinitionState:
        """核验原题权限后修订问题和标准；内容未变时保留原定义修订。"""
        with _evaluation_errors():
            return _state(
                await revise_evaluation_sample(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    sample_ref=sample_ref,
                    definition_digest=body.definition_digest,
                    query_text=body.query_text,
                    claim_edits=tuple(
                        (item.claim_ref, item.text, tuple(item.numeric_tuple_ordinals)) for item in body.claims
                    ),
                    numeric_tuples=tuple(
                        EvaluationNumericTupleV1(item.model_dump(mode="json")) for item in body.numeric_tuples
                    ),
                    query_route=body.query_route,
                    query_complexity=tuple(body.query_complexity),
                    definitions=self._management.definitions,
                    catalog=self._management.sources,
                    current=current,
                    utc_now=self._management.utc_now,
                )
            )

    async def exclude_samples(
        self, space_ref: Uuid7, dataset_ref: Uuid7, body: EvaluationSampleExclusionRequest, *, current: CurrentOperator
    ) -> EvaluationDefinitionState:
        """从未确认的开发校准草稿排除指定题目，保留原修订供对账。"""
        with _evaluation_errors():
            return _state(
                await exclude_development_evaluation_samples(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    definition_digest=body.definition_digest,
                    sample_refs=tuple(body.sample_refs),
                    definitions=self._management.definitions,
                    catalog=self._management.sources,
                    current=current,
                    utc_now=self._management.utc_now,
                )
            )

    async def confirm(
        self, space_ref: Uuid7, dataset_ref: Uuid7, body: EvaluationDefinitionConfirmation, *, current: CurrentOperator
    ) -> EvaluationDefinitionState:
        """以当前操作者确认指定定义修订，再回读实际保存的确认状态。"""
        with _evaluation_errors():
            return _state(
                await confirm_evaluation_definition(
                    space_ref=space_ref,
                    dataset_ref=dataset_ref,
                    definition_digest=body.definition_digest,
                    definitions=self._management.definitions,
                    catalog=self._management.sources,
                    current=current,
                    utc_now=self._management.utc_now,
                )
            )
