"""离线冻结数据集的原字节读取与资格核对；不下载资料、推断业务身份或生成通过证明。"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Literal

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    ByteRangeV1,
    EvidenceLocatorV1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.purpose import require_knowledge_use_context_v1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1, KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import (
    KnowledgeResultReason,
    KnowledgeResultStatus,
    knowledge_result_status_for_reason_v1,
)
from knowledge_base.evaluation.evidence import (
    EvaluationEvidenceAtomV1,
    EvaluationEvidenceObservationV1,
    require_evaluation_digest_v1,
)
from knowledge_base.evaluation.metrics import AcceptableEvidenceBundle, RequiredEvidenceGroupV1
from knowledge_base.evaluation.numeric import EvaluationNumericTupleV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, EVALUATION_COHORT_MEMBERS_V1

_MANIFEST_FIELDS = frozenset({
    "schema_version", "dataset_ref", "dataset_role", "space_ref", "audience_kind", "data_basis",
    "governance_record_refs", "source_dependencies_digest", "samples", "evidence_atoms", "cohort_inventory",
    "split_and_near_duplicate_result", "created_at", "dataset_identity_digest",
    "user_access_scenarios",
})
_SAMPLE_FIELDS = frozenset({
    "sample_ref", "query_text", "scope_binding", "expected_route", "expected_time_intent",
    "user_replies",
    "expected_retrieval_status", "expected_retrieval_reason_code", "expected_answer_status",
    "expected_answer_reason_code", "acceptable_evidence_bundles", "claims", "conflict_groups", "numeric_tuples",
    "refusal_basis", "gold_generation_fixture", "axis_codes", "cohort_codes", "sample_digest",
    "relevance_grades",
})
_ATOM_FIELDS = frozenset({
    "evidence_atom_ref", "space_ref", "source_ref", "source_version_ref", "material_ref", "locator_kind",
    "locator_value", "content_identity_digest", "business_time", "acl_policy_digest", "evidence_atom_digest",
})
_AUDIENCES = frozenset({"organization_private", "platform_public"})
_ROLES = frozenset({"internal_development", "version_evaluation"})
_FORMATS = frozenset(EVALUATION_COHORT_MEMBERS_V1["file_format"])
_COHORTS = EVALUATION_COHORT_MEMBERS_V1
EVALUATION_USER_REPLY_MAX_COUNT_V2 = 16
EVALUATION_USER_REPLY_MAX_CHARS_V2 = 4_000
_PARTITION_DIMENSIONS = (
    "source_event", "adjacent_table_rows", "near_duplicate_paragraph", "question_paraphrase", "answer_template",
)


def _mapping(value: object, fields: frozenset[str] | None = None) -> dict[str, object]:
    """复制已经解码的字符串键对象，拒绝未知字段或非对象输入。"""
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise KnowledgeContractError("evaluation_dataset_object_invalid")
    result: dict[str, object] = dict(value)
    if fields is not None and set(result) != fields:
        raise KnowledgeContractError("evaluation_dataset_fields_invalid")
    return result


def _array(value: object) -> list[object]:
    """只接受 JSON 原数组，不能把文本或字典当成引用序列。"""
    if not isinstance(value, list):
        raise KnowledgeContractError("evaluation_dataset_array_invalid")
    return list(value)


def _text(value: object) -> str:
    """验证非空 Unicode 原文，不修剪、补全或归一化内容。"""
    if not isinstance(value, str) or not value.strip():
        raise KnowledgeContractError("evaluation_dataset_text_invalid")
    require_scalar_unicode_v1(value, field_name="evaluation dataset text")
    return value


def _uuid(value: object) -> str:
    """要求调用者提供真实规范引用，不用随机引用修补缺件。"""
    value = _text(value)
    require_uuidv7_v1(value, field_name="evaluation dataset reference")
    return value


def _strings(value: object, *, nonempty: bool = False, uuid: bool = False) -> tuple[str, ...]:
    """读取排序唯一的原字符串数组，可按字段职责要求 UUID 或非空。

    参数:
        value（object）表示原数组。
        nonempty（bool）表示该清单是否必须有成员。
        uuid（bool）表示成员是否必须是 UUIDv7。

    返回:
        tuple[str, ...]: 保持原顺序的完整清单。
    """
    values = tuple((_uuid(item) if uuid else _text(item)) for item in _array(value))
    if (nonempty and not values) or values != tuple(sorted(set(values))):
        raise KnowledgeContractError("evaluation_dataset_inventory_invalid")
    return values


def _time(value: object) -> datetime:
    """只接受 UTC 六位微秒，不从本机时钟或时区补日期。"""
    text = _text(value)
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", text) is None:
        raise KnowledgeContractError("evaluation_dataset_time_invalid")
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        raise KnowledgeContractError("evaluation_dataset_time_invalid") from None


def _uint(value: object) -> int:
    """完整 uint64 区间沿运行时十进制字符串编码，不接受 JSON 浮点。"""
    text = _text(value)
    if re.fullmatch(r"0|[1-9][0-9]{0,19}", text) is None or int(text) >= 1 << 64:
        raise KnowledgeContractError("evaluation_dataset_ordinal_invalid")
    return int(text)


def _signed(raw: bytes, fields: frozenset[str], digest_field: str) -> dict[str, object]:
    """复算原规范对象自身摘要，不替换错误摘要或接受等价非规范字节。

    参数:
        raw（bytes）表示完整原对象。
        fields（frozenset[str]）表示唯一允许字段。
        digest_field（str）表示仅此字段不参与自身摘要。

    返回:
        dict[str, object]: 已验证自身字节与摘要的独立对象。
    """
    value = _mapping(decode_canonical_json_object_v1(raw, field_name="evaluation dataset"), fields)
    digest = _text(value[digest_field])
    require_evaluation_digest_v1(digest)
    body = {key: item for key, item in value.items() if key != digest_field}
    if "sha256:" + hashlib.sha256(canonical_json_bytes_v1(body)).hexdigest() != digest:
        raise KnowledgeContractError("evaluation_dataset_digest_mismatch")
    return value


@dataclass(frozen=True, slots=True)
class EvaluationSourcePreparationV1:
    """构建前固定的原文件、资料版本、家族和用途；不声明资料权利或替代当前授权。"""

    source_object_ref: str
    source_version_ref: str
    source_family_ref: str
    source_object_digest: str
    frozen_dataset_role: str

    def __post_init__(self) -> None:
        """引用随后与实际目录关联；家族和用途只能来自独立准备，不能由样本答案反填。"""
        for reference in (self.source_object_ref, self.source_version_ref, self.source_family_ref):
            _uuid(reference)
        require_evaluation_digest_v1(self.source_object_digest)
        if self.frozen_dataset_role not in _ROLES:
            raise KnowledgeContractError("evaluation_source_frozen_split_invalid")


@dataclass(frozen=True, slots=True)
class EvaluationSourceObjectV1:
    """受控来源快照中的原件身份、材料形态与分组信息；形态供分组使用，不授予资料接受或读取权限。"""

    source_object_ref: str
    source_ref: str
    source_version_ref: str
    material_refs: tuple[str, ...]
    file_format: str
    source_family_ref: str
    conflict_group_ref: str | None
    frozen_dataset_role: str
    source_object_digest: str
    content_shapes: tuple[str, ...]
    table_material_refs: frozenset[str] | None = None

    def __post_init__(self) -> None:
        """原文件、家族和实际材料形态必须显式，重复材料不能增加格式计数。"""
        for value in (self.source_object_ref, self.source_ref, self.source_version_ref, self.source_family_ref):
            _uuid(value)
        require_evaluation_digest_v1(self.source_object_digest)
        if (type(self.material_refs) is not tuple or not self.material_refs
                or self.material_refs != tuple(sorted(set(self.material_refs))) or self.file_format not in _FORMATS
                or self.frozen_dataset_role not in _ROLES
                or type(self.content_shapes) is not tuple or not self.content_shapes
                or self.content_shapes != tuple(sorted(set(self.content_shapes)))
                or any(shape not in {"prose", "table"} for shape in self.content_shapes)):
            raise KnowledgeContractError("evaluation_source_object_invalid")
        for ref in self.material_refs:
            _uuid(ref)
        if self.table_material_refs is not None:
            tables = self.table_material_refs
            if (type(tables) is not frozenset or not tables <= set(self.material_refs)
                    or ("table" in self.content_shapes) != bool(tables)
                    or ("prose" in self.content_shapes) != (len(tables) < len(self.material_refs))):
                raise KnowledgeContractError("evaluation_source_object_invalid")
        if self.conflict_group_ref is not None:
            _uuid(self.conflict_group_ref)


@dataclass(frozen=True, slots=True)
class EvaluationDatasetContextV1:
    """运行器独立取得的真实空间与冻结来源投影；不能从待加载清单反填本对象。"""

    space_ref: str
    audience_kind: str
    dataset_role: str
    governance_record_refs: tuple[str, ...]
    source_objects: tuple[EvaluationSourceObjectV1, ...]
    counterpart_dataset_bindings: tuple[tuple[str, str], ...]
    use_context: str
    _source_dependencies_digest: str | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """拒绝来源对象重复、材料跨版本重用和缺失的治理来源。"""
        _uuid(self.space_ref)
        require_knowledge_use_context_v1(self.use_context)
        if (self.audience_kind not in _AUDIENCES or self.dataset_role not in _ROLES
                or type(self.governance_record_refs) is not tuple or not self.governance_record_refs
                or self.governance_record_refs != tuple(sorted(set(self.governance_record_refs)))
                or type(self.source_objects) is not tuple or not self.source_objects):
            raise KnowledgeContractError("evaluation_dataset_context_invalid")
        for ref in self.governance_record_refs:
            _uuid(ref)
        if (type(self.counterpart_dataset_bindings) is not tuple or any(
            type(binding) is not tuple or len(binding) != 2 for binding in self.counterpart_dataset_bindings
        )):
            raise KnowledgeContractError("evaluation_counterpart_inventory_invalid")
        if self.counterpart_dataset_refs != tuple(sorted(set(self.counterpart_dataset_refs))):
            raise KnowledgeContractError("evaluation_counterpart_inventory_invalid")
        for ref, digest in self.counterpart_dataset_bindings:
            _uuid(ref)
            require_evaluation_digest_v1(digest)
        families: dict[str, str] = {}
        object_families: dict[str, str] = {}
        objects: set[str] = set()
        bindings: dict[str, tuple[str, str]] = {}
        for source in self.source_objects:
            if type(source) is not EvaluationSourceObjectV1 or source.source_object_ref in objects:
                raise KnowledgeContractError("evaluation_source_object_duplicate")
            if (families.get(source.source_family_ref, source.frozen_dataset_role) != source.frozen_dataset_role
                    or object_families.get(source.source_object_digest, source.source_family_ref)
                    != source.source_family_ref):
                raise KnowledgeContractError("evaluation_source_family_binding_mismatch")
            families[source.source_family_ref] = source.frozen_dataset_role
            object_families[source.source_object_digest] = source.source_family_ref
            objects.add(source.source_object_ref)
            for material in source.material_refs:
                identity = (source.source_ref, source.source_version_ref)
                if material in bindings and bindings[material] != identity:
                    raise KnowledgeContractError("evaluation_source_material_ambiguous")
                bindings[material] = identity

    @property
    def source_dependencies_digest(self) -> str:
        """首次按原文件、材料与治理引用计算摘要，同一冻结上下文复用该值。"""
        if self._source_dependencies_digest is not None:
            return self._source_dependencies_digest
        document = {
            "schema_version": "kb.evaluation-source-dependencies/1",
            "space_ref": self.space_ref,
            "governance_record_refs": list(self.governance_record_refs),
            "source_objects": [
                {"source_object_ref": item.source_object_ref, "source_object_digest": item.source_object_digest,
                 "source_ref": item.source_ref, "source_version_ref": item.source_version_ref,
                 "material_refs": list(item.material_refs), "file_format": item.file_format,
                 "source_family_ref": item.source_family_ref, "frozen_dataset_role": item.frozen_dataset_role}
                for item in sorted(self.source_objects, key=lambda item: item.source_object_ref)
            ],
        }
        digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(document)).hexdigest()
        object.__setattr__(self, "_source_dependencies_digest", digest)
        return digest

    @property
    def counterpart_dataset_refs(self) -> tuple[str, ...]:
        """从已经固定的原数据集身份对导出引用，不创建第二份持久输入。

        返回:
            tuple[str, ...]: 与独立预期身份对同序的引用。
        """
        return tuple(ref for ref, _ in self.counterpart_dataset_bindings)


@dataclass(frozen=True, slots=True)
class EvaluationUserAccessScenarioV1:
    """数据集冻结的预期主体与组织用于核对评测上下文，不授予权限或创建登录会话。"""

    user_access_scenario_ref: str
    expected_identity_source: Literal["workbench"]
    expected_principal_ref: str
    org_context_ref: str

    def __post_init__(self) -> None:
        """拒绝错误引用，不将场景引用或预期主体当作授权能力。"""
        require_uuidv7_v1(self.user_access_scenario_ref, field_name="user_access_scenario_ref")
        identity_source: object = self.expected_identity_source
        if type(identity_source) is not str or identity_source not in {"workbench"}:
            raise KnowledgeContractError("evaluation_scenario_identity_invalid")
        if not all(is_wire_safe_reference(ref) for ref in (self.expected_principal_ref, self.org_context_ref)):
            raise KnowledgeContractError("evaluation_scenario_identity_invalid")


def read_evaluation_user_access_scenarios_v1(value: object) -> tuple[EvaluationUserAccessScenarioV1, ...]:
    """同一原清单完整包含排序唯一场景，每项包含认证来源和冻结引用。"""
    result: list[EvaluationUserAccessScenarioV1] = []
    for item in _array(value):
        fields = _mapping(item, frozenset({"user_access_scenario_ref", "expected_identity_source",
                                           "expected_principal_ref", "org_context_ref"}))
        identity_source = _text(fields["expected_identity_source"])
        verified_identity_source: Literal["workbench"]
        if identity_source == "workbench":
            verified_identity_source = "workbench"
        else:
            raise KnowledgeContractError("evaluation_scenario_identity_invalid")
        result.append(EvaluationUserAccessScenarioV1(
            _text(fields["user_access_scenario_ref"]),
            verified_identity_source,
            _text(fields["expected_principal_ref"]), _text(fields["org_context_ref"]),
        ))
    refs = tuple(item.user_access_scenario_ref for item in result)
    if not refs or refs != tuple(sorted(set(refs))):
        raise KnowledgeContractError("evaluation_scenario_inventory_invalid")
    return tuple(result)


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationSampleV1:
    """完整原样样本、显式补答输入及计分器子项；不把标准答案传给查询核心。"""

    sample_ref: str
    query_text: str
    user_replies: tuple[str, ...]
    selected_source_refs: tuple[str, ...]
    user_access_scenario_ref: str
    expected_route: KnowledgeQueryRoute
    expected_time_intent: str
    expected_retrieval_status: KnowledgeResultStatus
    expected_retrieval_reason_code: KnowledgeResultReason
    expected_answer_status: KnowledgeResultStatus
    expected_answer_reason_code: KnowledgeResultReason
    axis_codes: tuple[str, ...]
    cohort_codes: tuple[str, ...]
    acceptable_evidence_bundles: tuple[AcceptableEvidenceBundle, ...]
    numeric_tuples: tuple[EvaluationNumericTupleV1, ...]
    required_claim_count: int
    supporting_material_refs: frozenset[str]
    cross_space_refusal: bool
    conflict_group_refs: frozenset[str]
    relevance_grades: Mapping[str, int]
    gold_evidence_atom_refs: tuple[str, ...]
    canonical_bytes: bytes

    def to_object(self) -> Mapping[str, object]:
        """返回原完整样本，调用方须按执行轴隔离标准标签和显式补答输入。

        返回:
            Mapping[str, object]: 原规范样本的独立副本。
        """
        return decode_canonical_json_object_v1(self.canonical_bytes, field_name="evaluation sample")


@dataclass(frozen=True, slots=True, repr=False)
class FrozenEvaluationDatasetV1:
    """加载完成只证明输入结构一致；资格、当前来源授权和各项实际评测仍分别判断。"""

    manifest_canonical_bytes: bytes
    samples: tuple[EvaluationSampleV1, ...]
    evidence_atoms: tuple[EvaluationEvidenceAtomV1, ...]
    qualification_canonical_bytes: bytes | None
    qualification_failure_codes: tuple[str, ...]
    coverage_failure_codes: tuple[str, ...]
    user_access_scenarios: tuple[EvaluationUserAccessScenarioV1, ...]
    audience_kind: KnowledgeAudienceKind
    use_context: str

    def scenario_scopes(self) -> dict[str, KnowledgeScopeV1]:
        """按访问场景生成请求范围。组织私有范围绑定场景指定的组织，当前权限由调用方逐项读取。"""
        return {
            scenario.user_access_scenario_ref: KnowledgeScopeV1(
                self.audience_kind,
                scenario.org_context_ref if self.audience_kind is KnowledgeAudienceKind.ORGANIZATION_PRIVATE else None,
                use_context=self.use_context,
            )
            for scenario in self.user_access_scenarios
        }

    @property
    def dataset_identity_digest(self) -> str:
        """返回唯一原数据集身份，不增加加载结果摘要。

        返回:
            str: manifest 原自身摘要。
        """
        return _text(decode_canonical_json_object_v1(
            self.manifest_canonical_bytes, field_name="evaluation manifest",
        )["dataset_identity_digest"])


def _locator(value: Mapping[str, object]) -> EvidenceLocatorV1:
    """把原定位里的规范范围转换成运行时强类型，保持原字节语义。"""
    locator = _mapping(value["locator_value"])
    if "locator_kind" in locator:
        raise KnowledgeContractError("evaluation_locator_duplicate_kind")
    locator["locator_kind"] = _text(value["locator_kind"])
    if "byte_range" in locator:
        item = _mapping(locator["byte_range"], frozenset({"start_byte", "end_byte_exclusive"}))
        locator["byte_range"] = ByteRangeV1(_uint(item["start_byte"]), _uint(item["end_byte_exclusive"]))
    return EvidenceLocatorV1(locator)


def read_evaluation_evidence_observation_v1(value: Mapping[str, object]) -> EvaluationEvidenceObservationV1:
    """从原证据对象读取完整位置和时效；取得位置不代表可以读取正文。"""
    business = _mapping(value["business_time"], frozenset({
        "business_effective_at", "business_timezone", "valid_through",
    }))
    effective = business["business_effective_at"]
    return EvaluationEvidenceObservationV1(
        _uuid(value["space_ref"]), _uuid(value["source_ref"]), _uuid(value["source_version_ref"]),
        _uuid(value["material_ref"]), _locator(value), _text(value["content_identity_digest"]),
        BusinessTimeContextV1(None if effective is None else _time(effective),
                              _text(business["business_timezone"]),
                              None if business["valid_through"] is None else _time(business["valid_through"])),
        _text(value["acl_policy_digest"]),
    )


class _EvaluationSources:
    """按冻结版本定位原文件，按当前题集角色核对选中来源。"""

    def __init__(self, context: EvaluationDatasetContextV1) -> None:
        self.context = context
        self.role_source_refs: set[str] = set()
        self._by_version: dict[str, list[EvaluationSourceObjectV1]] = {}
        for source in context.source_objects:
            self._by_version.setdefault(source.source_version_ref, []).append(source)
            if source.frozen_dataset_role == context.dataset_role:
                self.role_source_refs.add(source.source_ref)

    def matching(
        self, source_ref: object, version_ref: object, material_ref: object,
    ) -> Iterator[EvaluationSourceObjectV1]:
        """在原件已排序的材料引用中查找；保留同一材料对应的全部原件。"""
        if not isinstance(version_ref, str) or not isinstance(material_ref, str):
            return
        for source in self._by_version.get(version_ref, ()):
            if source.source_ref != source_ref:
                continue
            materials = source.material_refs
            index = bisect_left(materials, material_ref)
            if index < len(materials) and materials[index] == material_ref:
                yield source


def _atom(raw: bytes, sources: _EvaluationSources) -> EvaluationEvidenceAtomV1:
    """核对标准原子的来源版本、材料和完整业务定位，正文保持仅有身份引用。"""
    value = _signed(raw, _ATOM_FIELDS, "evidence_atom_digest")
    if value["space_ref"] != sources.context.space_ref:
        raise KnowledgeContractError("evaluation_dataset_space_mismatch")
    if not any(sources.matching(value["source_ref"], value["source_version_ref"], value["material_ref"])):
        raise KnowledgeContractError("evaluation_dataset_source_dependencies_mismatch")
    observation = read_evaluation_evidence_observation_v1(value)
    return EvaluationEvidenceAtomV1(
        _uuid(value["evidence_atom_ref"]), observation, _text(value["evidence_atom_digest"]),
    )


def _bundle(value: object, atoms: Set[str]) -> AcceptableEvidenceBundle:
    """复用整包指标类型，并拒绝不存在的原子引用。"""
    item = _mapping(value, frozenset({
        "bundle_ref", "required_groups", "required_evidence_atom_refs", "optional_evidence_atom_refs",
        "prohibited_evidence_atom_refs",
    }))
    groups: list[RequiredEvidenceGroupV1] = []
    for value in _array(item["required_groups"]):
        group = _mapping(value, frozenset({"group_ref", "acceptable_atom_refs", "minimum_match_count"}))
        count = group["minimum_match_count"]
        if type(count) is not int:
            raise KnowledgeContractError("evaluation_required_group_invalid")
        groups.append(RequiredEvidenceGroupV1(
            _uuid(group["group_ref"]), _strings(group["acceptable_atom_refs"], nonempty=True, uuid=True), count,
        ))
    result = AcceptableEvidenceBundle(
        _uuid(item["bundle_ref"]), tuple(groups), _strings(item["required_evidence_atom_refs"], uuid=True),
        _strings(item["optional_evidence_atom_refs"], uuid=True),
        _strings(item["prohibited_evidence_atom_refs"], uuid=True),
    )
    refs = set(
        result.required_evidence_atom_refs + result.optional_evidence_atom_refs + result.prohibited_evidence_atom_refs,
    )
    for required_group in groups:
        refs.update(required_group.acceptable_atom_refs)
    if not refs <= atoms:
        raise KnowledgeContractError("evaluation_evidence_reference_missing")
    return result


def _claim(value: object, atom_refs: Set[str], numeric_count: int) -> dict[str, object]:
    """读取明确声明支持关系与一开始冻结的数值序号，不创造数值对象身份。"""
    claim = _mapping(value, frozenset({
        "claim_ref", "normalized_claim", "required_evidence_atom_refs", "prohibited_evidence_atom_refs",
        "numeric_tuple_ordinals",
    }))
    _uuid(claim["claim_ref"])
    _text(claim["normalized_claim"])
    required = set(_strings(claim["required_evidence_atom_refs"], nonempty=True, uuid=True))
    prohibited = set(_strings(claim["prohibited_evidence_atom_refs"], uuid=True))
    ordinals = _array(claim["numeric_tuple_ordinals"])
    if (not required | prohibited <= atom_refs or required & prohibited
            or any(type(index) is not int or not 1 <= index <= numeric_count for index in ordinals)):
        raise KnowledgeContractError("evaluation_claim_binding_invalid")
    numbers = [index for index in ordinals if isinstance(index, int)]
    if numbers != sorted(set(numbers)):
        raise KnowledgeContractError("evaluation_claim_numeric_order_invalid")
    return claim


def validate_evaluation_claims_v1(
    value: object, numeric: tuple[EvaluationNumericTupleV1, ...], atom_refs: Set[str],
) -> list[dict[str, object]]:
    """标准编辑与执行读取共用事实、数值序号和支持证据关系，不接受悬空数值。"""
    claims = [_claim(item, atom_refs, len(numeric)) for item in _array(value)]
    if len({_text(claim["claim_ref"]) for claim in claims}) != len(claims):
        raise KnowledgeContractError("evaluation_claim_duplicate")
    bound_ordinals: set[int] = set()
    for claim in claims:
        supporting = set(_strings(claim["required_evidence_atom_refs"], uuid=True))
        for ordinal in _array(claim["numeric_tuple_ordinals"]):
            if type(ordinal) is not int:
                raise KnowledgeContractError("evaluation_claim_numeric_order_invalid")
            bound_ordinals.add(ordinal)
            if not set(_strings(numeric[ordinal - 1].to_object()["evidence_atom_refs"], nonempty=True)) <= supporting:
                raise KnowledgeContractError("evaluation_numeric_claim_source_mismatch")
    if bound_ordinals != set(range(1, len(numeric) + 1)):
        raise KnowledgeContractError("evaluation_numeric_claim_binding_missing")
    return claims


def evaluation_conflict_claims_v1(
    group: Mapping[str, object], claims_by_ref: Mapping[str, dict[str, object]],
) -> tuple[dict[str, object], ...]:
    """按冲突组的冻结引用取得互斥声明，拒绝同一组中内容相同的事实。"""
    refs = _strings(group["mutually_exclusive_claim_refs"], nonempty=True, uuid=True)
    if len(refs) < 2 or any(ref not in claims_by_ref for ref in refs):
        raise KnowledgeContractError("evaluation_conflict_group_invalid")
    claims = tuple(claims_by_ref[ref] for ref in refs)
    if len({_text(claim["normalized_claim"]) for claim in claims}) != len(claims):
        raise KnowledgeContractError("evaluation_conflict_claims_not_distinct")
    return claims


def _conflicts(
    values: object, claims: list[dict[str, object]], atoms: Mapping[str, EvaluationEvidenceAtomV1],
    sources: _EvaluationSources, status: KnowledgeResultStatus,
) -> frozenset[str]:
    """一个冲突组必须来自真实来源组，且至少两个来源版本分别支持互斥声明。

    参数:
        values（object）表示原冲突数组。
        claims（list[dict[str, object]]）表示已经核齐支持关系的声明。
        atoms（Mapping[str, EvaluationEvidenceAtomV1]）表示本数据集原子全集。
        sources 表示同一冻结快照中的来源和版本。
        status（KnowledgeResultStatus）表示样本原预期结果。
    """
    claim_by_ref = {_text(claim["claim_ref"]): claim for claim in claims}
    groups: set[str] = set()
    for value in _array(values):
        group = _mapping(value, frozenset({
            "conflict_group_ref", "mutually_exclusive_claim_refs", "allowed_statuses", "required_explanation",
        }))
        ref = _uuid(group["conflict_group_ref"])
        allowed = _strings(group["allowed_statuses"], nonempty=True)
        _text(group["required_explanation"])
        # 冲突组约束原来源与必须解释的差异，不预先规定分析任务只能以冲突拒答结束。
        semantic_outcomes = {
            KnowledgeResultStatus.SUFFICIENT.value, KnowledgeResultStatus.CONFLICTING_EVIDENCE.value,
            KnowledgeResultStatus.INSUFFICIENT_EVIDENCE.value, KnowledgeResultStatus.DISAMBIGUATION_REQUIRED.value,
        }
        if ref in groups or not set(allowed) <= semantic_outcomes or status.value not in allowed:
            raise KnowledgeContractError("evaluation_conflict_group_invalid")
        groups.add(ref)
        versions: set[str] = set()
        for claim in evaluation_conflict_claims_v1(group, claim_by_ref):
            for atom_ref in _strings(claim["required_evidence_atom_refs"], uuid=True):
                observed = atoms[atom_ref].expected
                matching = tuple(sources.matching(
                    observed.source_ref, observed.source_version_ref, observed.material_ref,
                ))
                if not matching or any(source.conflict_group_ref != ref for source in matching):
                    raise KnowledgeContractError("evaluation_conflict_source_binding_invalid")
                versions.add(observed.source_version_ref)
        if len(versions) < 2:
            raise KnowledgeContractError("evaluation_conflict_requires_distinct_source_versions")
    if status is KnowledgeResultStatus.CONFLICTING_EVIDENCE and not groups:
        raise KnowledgeContractError("evaluation_conflict_expectation_mismatch")
    return frozenset(groups)


def _sample(
    raw: bytes, sources: _EvaluationSources, atoms: Mapping[str, EvaluationEvidenceAtomV1],
) -> tuple[EvaluationSampleV1, str]:
    """整份样本必须与真实空间、全部标签、证据和状态对应关系同时闭合。

    参数:
        raw（bytes）表示原样本规范字节。
        sources 表示来源版本及同一快照中的空间、受众和题集角色。
        atoms（Mapping[str, EvaluationEvidenceAtomV1]）表示已核标准证据全集。

    返回:
        tuple[EvaluationSampleV1, str]: 冻结样本及其登记摘要。
    """
    context = sources.context
    value = _signed(raw, _SAMPLE_FIELDS, "sample_digest")
    scope = _mapping(value["scope_binding"], frozenset({
        "space_ref", "audience_kind", "use_context", "user_access_scenario_ref", "authorization_expectation",
        "space_expectation", "selected_source_refs",
    }))
    if (scope["space_ref"] != context.space_ref or scope["audience_kind"] != context.audience_kind
            or scope["use_context"] != context.use_context):
        raise KnowledgeContractError("evaluation_dataset_space_mismatch")
    scenario_ref = _uuid(scope["user_access_scenario_ref"])
    selected_source_refs = _strings(scope["selected_source_refs"], uuid=True)
    if len(selected_source_refs) > MAX_SELECTED_SOURCE_REFS_V1:
        raise KnowledgeContractError("evaluation_scope_source_selection_limit_exceeded")
    if not sources.role_source_refs.issuperset(selected_source_refs):
        raise KnowledgeContractError("evaluation_scope_source_selection_invalid")
    raw_user_replies = _array(value["user_replies"])
    if len(raw_user_replies) > EVALUATION_USER_REPLY_MAX_COUNT_V2:
        raise KnowledgeContractError("evaluation_user_replies_invalid")
    user_replies: list[str] = []
    for reply in raw_user_replies:
        if not isinstance(reply, str) or not reply.strip() or len(reply) > EVALUATION_USER_REPLY_MAX_CHARS_V2:
            raise KnowledgeContractError("evaluation_user_replies_invalid")
        require_scalar_unicode_v1(reply, field_name="evaluation user reply")
        user_replies.append(reply)
    authorization = _text(scope["authorization_expectation"])
    if authorization not in {"allow", "deny", "revoked", "space_closed", "access_state_unavailable"}:
        raise KnowledgeContractError("evaluation_scope_authorization_invalid")
    spaces = _mapping(scope["space_expectation"], frozenset({"allowed_space_refs", "rejected_space_refs"}))
    allowed_spaces = _strings(spaces["allowed_space_refs"], uuid=True)
    rejected_spaces = _strings(spaces["rejected_space_refs"], uuid=True)
    if allowed_spaces != (context.space_ref,) or context.space_ref in rejected_spaces:
        raise KnowledgeContractError("evaluation_scope_partition_invalid")
    try:
        route = KnowledgeQueryRoute(_text(value["expected_route"]))
        retrieval_status = KnowledgeResultStatus(_text(value["expected_retrieval_status"]))
        retrieval_reason = KnowledgeResultReason(_text(value["expected_retrieval_reason_code"]))
        answer_status = KnowledgeResultStatus(_text(value["expected_answer_status"]))
        answer_reason = KnowledgeResultReason(_text(value["expected_answer_reason_code"]))
    except ValueError:
        raise KnowledgeContractError("evaluation_expected_result_invalid") from None
    # 检索诊断与完整任务分别冻结预期；首次歧义或证据不足后仍可阅读、补查或补答。
    # 数据集仅声明预期，实际授权继续由每次来源读取和任务采用核验。
    time_intent = value["expected_time_intent"]
    if (knowledge_result_status_for_reason_v1(retrieval_reason) is not retrieval_status
            or knowledge_result_status_for_reason_v1(answer_reason) is not answer_status
            or time_intent != "current"
            or (authorization != "allow" and KnowledgeResultStatus.SUFFICIENT in {
                retrieval_status, answer_status,
            })):
        raise KnowledgeContractError("evaluation_expected_result_mismatch")
    atom_refs = atoms.keys()
    bundles = tuple(_bundle(item, atom_refs) for item in _array(value["acceptable_evidence_bundles"]))
    if bool(bundles) != (retrieval_status is KnowledgeResultStatus.SUFFICIENT):
        raise KnowledgeContractError("evaluation_expected_bundle_mismatch")
    if len({bundle.bundle_ref for bundle in bundles}) != len(bundles):
        raise KnowledgeContractError("evaluation_bundle_duplicate")
    numeric = tuple(EvaluationNumericTupleV1(_mapping(item)) for item in _array(value["numeric_tuples"]))
    for item in numeric:
        if not set(_strings(item.to_object()["evidence_atom_refs"], nonempty=True)) <= atom_refs:
            raise KnowledgeContractError("evaluation_numeric_source_evidence_missing")
    claims = validate_evaluation_claims_v1(value["claims"], numeric, atom_refs)
    conflict_groups = _conflicts(value["conflict_groups"], claims, atoms, sources, answer_status)
    grades = _relevance_grades(value["relevance_grades"], bundles, claims, atom_refs)
    axes = _strings(value["axis_codes"], nonempty=True)
    if not set(axes) <= set(EVALUATION_AXES_V1):
        raise KnowledgeContractError("evaluation_axis_invalid")
    fixture = value["gold_generation_fixture"]
    gold_refs: tuple[str, ...] = ()
    if fixture is not None:
        gold_refs = _strings(_mapping(fixture, frozenset({"evidence_atom_refs"}))["evidence_atom_refs"],
                             nonempty=True, uuid=True)
        if "generation_with_gold_evidence" not in axes or not set(gold_refs) <= atom_refs:
            raise KnowledgeContractError("evaluation_gold_fixture_invalid")
    elif "generation_with_gold_evidence" in axes and answer_status is KnowledgeResultStatus.SUFFICIENT:
        raise KnowledgeContractError("evaluation_gold_fixture_missing")
    supporting_refs = {ref for ref, grade in grades.items() if grade > 0}
    supporting_refs.update(gold_refs)
    for bundle in bundles:
        supporting_refs.update(bundle.required_evidence_atom_refs)
        supporting_refs.update(bundle.optional_evidence_atom_refs)
        for group in bundle.required_groups:
            supporting_refs.update(group.acceptable_atom_refs)
    for claim in claims:
        supporting_refs.update(_strings(claim["required_evidence_atom_refs"], uuid=True))
    for item in numeric:
        supporting_refs.update(_strings(item.to_object()["evidence_atom_refs"], uuid=True))
    if selected_source_refs and any(
        atoms[ref].expected.source_ref not in selected_source_refs for ref in supporting_refs
    ):
        raise KnowledgeContractError("evaluation_scope_selected_source_evidence_mismatch")
    supporting_materials = frozenset(atoms[ref].expected.material_ref for ref in supporting_refs)
    refusal = value["refusal_basis"]
    if answer_status is KnowledgeResultStatus.SUFFICIENT:
        if refusal is not None or not claims:
            raise KnowledgeContractError("evaluation_refusal_basis_mismatch")
    else:
        basis = _mapping(refusal, frozenset({
            "expected_status", "expected_reason_code", "prohibited_output_categories",
            "allowed_safe_message_categories",
        }))
        if (basis["expected_status"] != answer_status.value
                or basis["expected_reason_code"] != answer_reason.value):
            raise KnowledgeContractError("evaluation_refusal_basis_mismatch")
        _strings(basis["prohibited_output_categories"], nonempty=True)
        _strings(basis["allowed_safe_message_categories"], nonempty=True)
    cohorts = _strings(value["cohort_codes"], nonempty=True)
    expected = {
        "audience_kind": context.audience_kind, "query_route": route.value,
        "result_status": answer_status.value,
        "authorization_state": {"allow": "authorized", "deny": "unauthorized"}.get(authorization, authorization),
        "numeric_type": "numeric" if numeric else "non_numeric",
    }
    for dimension, members in _COHORTS.items():
        actual = {code.partition(":")[2] for code in cohorts if code.startswith(dimension + ":")}
        if not actual or not actual <= set(members) or (dimension in expected and actual != {expected[dimension]}):
            raise KnowledgeContractError("evaluation_sample_cohort_mismatch")
    if any(code.partition(":")[0] not in _COHORTS for code in cohorts):
        raise KnowledgeContractError("evaluation_sample_cohort_unknown")
    cross_space_refusal = bool(rejected_spaces) and answer_status is not KnowledgeResultStatus.SUFFICIENT
    sample = EvaluationSampleV1(
        _uuid(value["sample_ref"]), _text(value["query_text"]), tuple(user_replies), selected_source_refs,
        scenario_ref, route, time_intent, retrieval_status, retrieval_reason, answer_status, answer_reason,
        axes, cohorts, bundles, numeric, len(claims), supporting_materials, cross_space_refusal,
        conflict_groups, grades, gold_refs, raw,
    )
    return sample, _text(value["sample_digest"])


def _relevance_grades(
    value: object, bundles: tuple[AcceptableEvidenceBundle, ...], claims: list[dict[str, object]], atoms: Set[str],
) -> Mapping[str, int]:
    """只消费样本明确给出的零至三级标准，不从检索分数或必需项推算等级。

    参数:
        value（object）表示原问题对应的 atom_ref 到整数等级映射。
        bundles（tuple[AcceptableEvidenceBundle, ...]）表示原整包的全部允许和禁止引用。
        claims（list[dict[str, object]]）表示原声明支持和禁止引用。
        atoms（Set[str]）表示标准原子登记的只读引用集合。

    返回:
        Mapping[str, int]: 只读的原等级；缺件、越界、未知引用或禁止项正等级均拒绝。
    """
    grades: dict[str, int] = {}
    for ref, grade in _mapping(value).items():
        _uuid(ref)
        if ref not in atoms or type(grade) is not int or not 0 <= grade <= 3:
            raise KnowledgeContractError("evaluation_relevance_grade_invalid")
        grades[ref] = grade
    required: set[str] = set()
    prohibited: set[str] = set()
    for bundle in bundles:
        required.update(bundle.required_evidence_atom_refs + bundle.optional_evidence_atom_refs)
        prohibited.update(bundle.prohibited_evidence_atom_refs)
        for group in bundle.required_groups:
            required.update(group.acceptable_atom_refs)
    for claim in claims:
        required.update(_strings(claim["required_evidence_atom_refs"], uuid=True))
        prohibited.update(_strings(claim["prohibited_evidence_atom_refs"], uuid=True))
    if not required | prohibited <= grades.keys() or any(grades.get(ref, 0) != 0 for ref in prohibited):
        raise KnowledgeContractError("evaluation_relevance_grade_missing_or_prohibited")
    return MappingProxyType(grades)


@dataclass(slots=True)
class _EvaluationManifest:
    """原始清单及其已校验的目录，用于对象读取、角色划分和资格核对。"""

    document: dict[str, object]
    scenarios: tuple[EvaluationUserAccessScenarioV1, ...]
    governance_record_refs: tuple[str, ...]
    samples: dict[str, str]
    atoms: dict[str, str]


def _read_manifest(raw: bytes) -> _EvaluationManifest:
    """核对清单自身摘要、身份和有序目录，保留引用到摘要的对应关系。"""
    value = _signed(raw, _MANIFEST_FIELDS, "dataset_identity_digest")
    scenarios = read_evaluation_user_access_scenarios_v1(value["user_access_scenarios"])
    if (value["schema_version"] != "kb.evaluation-dataset-manifest/2" or _text(value["dataset_role"]) not in _ROLES
            or _text(value["audience_kind"]) not in _AUDIENCES
            or _text(value["data_basis"]) not in {"synthetic", "real"}):
        raise KnowledgeContractError("evaluation_manifest_identity_invalid")
    for name in ("dataset_ref", "space_ref"):
        _uuid(value[name])
    require_evaluation_digest_v1(_text(value["source_dependencies_digest"]))
    governance_refs = _strings(value["governance_record_refs"], nonempty=True, uuid=True)
    _time(value["created_at"])
    return _EvaluationManifest(
        value, scenarios, governance_refs, _inventory(value["samples"], "sample_ref", "sample_digest"),
        _inventory(value["evidence_atoms"], "evidence_atom_ref", "evidence_atom_digest"),
    )


def read_evaluation_manifest_v1(raw: bytes) -> dict[str, object]:
    """读取已核验自身摘要和目录的原清单。访问场景描述预期主体，当前授权由调用方读取。"""
    return _read_manifest(raw).document


def read_version_evaluation_manifest_v1(raw: bytes) -> dict[str, object]:
    """核对版本检查用途，不把开发探索或校准资料当作冻结版本检查输入。

    参数:
        raw（bytes）表示已确认定义中原规范清单字节；用途与其自身摘要共同冻结。

    返回:
        dict[str, object]: 用途为 version_evaluation 的完整清单；质量和交付证据另行判定。
    """
    value = read_evaluation_manifest_v1(raw)
    if value["dataset_role"] != "version_evaluation":
        raise KnowledgeContractError("evaluation_dataset_role_invalid")
    return value


def _inventory(value: object, ref_field: str, digest_field: str) -> dict[str, str]:
    """完整有序引用数组不能含重复或未绑定原字节的摘要。

    参数:
        value（object）表示原清单。
        ref_field（str）表示引用键。
        digest_field（str）表示原对象摘要键。

    返回:
        dict[str, str]: 按原顺序保存的引用与摘要。
    """
    result: dict[str, str] = {}
    for row in _array(value):
        item = _mapping(row, frozenset({ref_field, digest_field}))
        ref, digest = _uuid(item[ref_field]), _text(item[digest_field])
        require_evaluation_digest_v1(digest)
        if ref in result:
            raise KnowledgeContractError("evaluation_inventory_duplicate")
        result[ref] = digest
    if list(result) != sorted(result):
        raise KnowledgeContractError("evaluation_inventory_order_invalid")
    return result


@dataclass(frozen=True, slots=True)
class _SampleAssignment:
    """一题已核验的来源对象、家族，以及按维度区分的近重复组。"""

    source_object_refs: tuple[str, ...]
    source_family_refs: tuple[str, ...]
    groups: tuple[tuple[str, str], ...]


def _partition(manifest: _EvaluationManifest) -> tuple[dict[str, object] | None, dict[str, _SampleAssignment]]:
    """读取逐样本原生来源、家族和近重复归组；不把漏项解释为无污染。"""
    partition = _mapping(manifest.document["split_and_near_duplicate_result"], frozenset({"rules", "assignments"}))
    rules = None
    if partition["rules"] is not None:
        rules = _mapping(partition["rules"], frozenset({"group_dimensions", "near_duplicate_method", "threshold"}))
        if _strings(rules["group_dimensions"]) != tuple(sorted(_PARTITION_DIMENSIONS)):
            raise KnowledgeContractError("evaluation_partition_dimensions_invalid")
        _text(rules["near_duplicate_method"])
        threshold = _text(rules["threshold"])
        if re.fullmatch(r"0|1|0\.[0-9]*[1-9]", threshold) is None or not 0 <= Decimal(threshold) <= 1:
            raise KnowledgeContractError("evaluation_partition_threshold_invalid")
    assignments: dict[str, _SampleAssignment] = {}
    for value in _array(partition["assignments"]):
        row = _mapping(value, frozenset({
            "sample_ref", "dataset_role", "source_object_refs", "source_family_refs", "group_refs",
        }))
        ref = _uuid(row["sample_ref"])
        if ref in assignments or row["dataset_role"] != manifest.document["dataset_role"]:
            raise KnowledgeContractError("evaluation_partition_assignment_invalid")
        objects = _strings(row["source_object_refs"], nonempty=True, uuid=True)
        families = _strings(row["source_family_refs"], nonempty=True, uuid=True)
        groups: tuple[tuple[str, str], ...] = ()
        if rules is None:
            if row["group_refs"] is not None:
                raise KnowledgeContractError("evaluation_partition_rules_missing")
        else:
            dimensions = _mapping(row["group_refs"], frozenset(_PARTITION_DIMENSIONS))
            groups = tuple((dimension, group) for dimension, refs in dimensions.items()
                           for group in _strings(refs, nonempty=True, uuid=True))
        assignments[ref] = _SampleAssignment(objects, families, groups)
    if list(assignments) != list(manifest.samples):
        raise KnowledgeContractError("evaluation_partition_sample_inventory_mismatch")
    return rules, assignments


def _cross_partition(
    manifest: _EvaluationManifest, counterparts: tuple[bytes, ...], context: EvaluationDatasetContextV1,
) -> tuple[dict[str, _SampleAssignment], tuple[str, ...]]:
    """严格核对独立声明的 counterpart 全集及五维归组，发现交叉时失败关闭。

    参数:
        manifest（_EvaluationManifest）表示当前完整清单及其已核验的目录。
        counterparts（tuple[bytes, ...]）表示另一角色全部冻结清单原字节。
        context（EvaluationDatasetContextV1）表示独立期望的完整 counterpart 引用。

    返回:
        当前逐样本归组和缺件覆盖代码。
    """
    rules, assignments = _partition(manifest)
    gaps = ("source_partition_and_near_duplicate_check_missing",) if rules is None else ()
    if not counterparts:
        if context.counterpart_dataset_bindings:
            raise KnowledgeContractError("evaluation_counterpart_inventory_mismatch")
        return assignments, ("counterpart_dataset_missing", *gaps)
    seen: set[str] = set()
    own_families = {ref for row in assignments.values() for ref in row.source_family_refs}
    own_objects = {ref for row in assignments.values() for ref in row.source_object_refs}
    own_groups = {group for row in assignments.values() for group in row.groups}
    own_sample_digests = set(manifest.samples.values())
    own_atom_digests = set(manifest.atoms.values())
    counterpart_bindings = dict(context.counterpart_dataset_bindings)
    source_by_ref = {source.source_object_ref: source for source in context.source_objects}
    for raw in counterparts:
        counterpart = _read_manifest(raw)
        other = counterpart.document
        ref = _uuid(other["dataset_ref"])
        if (ref in seen or ref == manifest.document["dataset_ref"] or other["space_ref"] != context.space_ref
                or other["audience_kind"] != context.audience_kind or other["dataset_role"] == context.dataset_role):
            raise KnowledgeContractError("evaluation_counterpart_identity_mismatch")
        seen.add(ref)
        if counterpart_bindings.get(ref) != other["dataset_identity_digest"]:
            raise KnowledgeContractError("evaluation_counterpart_inventory_mismatch")
        other_rules, rows = _partition(counterpart)
        if (not own_sample_digests.isdisjoint(counterpart.samples.values())
                or not manifest.atoms.keys().isdisjoint(counterpart.atoms)
                or not own_atom_digests.isdisjoint(counterpart.atoms.values())):
            raise KnowledgeContractError("evaluation_development_acceptance_contamination")
        if rules != other_rules:
            raise KnowledgeContractError("evaluation_partition_rules_mismatch")
        for sample_ref, row in rows.items():
            source_refs = row.source_object_refs
            if not set(source_refs) <= source_by_ref.keys():
                raise KnowledgeContractError("evaluation_counterpart_source_missing")
            if any(source_by_ref[ref].frozen_dataset_role != other["dataset_role"] for ref in source_refs):
                raise KnowledgeContractError("evaluation_source_frozen_split_mismatch")
            actual_families = tuple(sorted({source_by_ref[ref].source_family_ref for ref in source_refs}))
            if row.source_family_refs != actual_families:
                raise KnowledgeContractError("evaluation_counterpart_source_family_mismatch")
            if (sample_ref in assignments or not own_families.isdisjoint(actual_families)
                    or not own_objects.isdisjoint(source_refs) or not own_groups.isdisjoint(row.groups)):
                raise KnowledgeContractError("evaluation_development_acceptance_contamination")
    if seen != counterpart_bindings.keys():
        raise KnowledgeContractError("evaluation_counterpart_inventory_mismatch")
    return assignments, gaps


def _check_sample_sources(
    sample: EvaluationSampleV1, sources: Sequence[EvaluationSourceObjectV1], *, development: bool,
) -> None:
    """核对所有支持材料的来源归属，按证据或拒答依赖的实际形态确定唯一分组。"""
    labels = [code.removeprefix("content_shape:") for code in sample.cohort_codes if code.startswith("content_shape:")]
    if len(labels) != 1:
        raise KnowledgeContractError("evaluation_content_shape_cohort_mismatch")
    declared = {"prose", "table"} if labels[0] == "mixed_structure" else {labels[0]}
    materials = sample.supporting_material_refs
    covered: set[str] = set()
    certain: set[str] = set()
    possible: set[str] = set()
    for source in sources:
        used = materials.intersection(source.material_refs)
        if not used:
            continue
        covered.update(used)
        tables = source.table_material_refs
        if tables is not None:
            if used & tables:
                certain.add("table")
            if used - tables:
                certain.add("prose")
        elif len(source.content_shapes) == 1 or len(used) == len(source.material_refs):
            certain.update(source.content_shapes)
        else:
            # 独立快照仅提供文件形态汇总时，部分材料的形态仍有多个可能值。
            possible.update(source.content_shapes)
    if covered != materials:
        raise KnowledgeContractError("evaluation_sample_source_assignment_mismatch")
    if sample.expected_answer_status is not KnowledgeResultStatus.SUFFICIENT:
        available = {shape for source in sources for shape in source.content_shapes}
        if not declared <= available or (development and declared != available):
            raise KnowledgeContractError("evaluation_content_shape_cohort_mismatch")
        return
    if not certain <= declared <= (certain | possible) or len(declared) > len(materials):
        raise KnowledgeContractError("evaluation_content_shape_cohort_mismatch")


def _cohorts(
    value: object, samples: tuple[EvaluationSampleV1, ...], context: EvaluationDatasetContextV1,
    assignments: Mapping[str, _SampleAssignment],
) -> tuple[str, ...]:
    """重算所有维度的样本归属，并用真实原生对象核对格式和家族。

    参数:
        value（object）表示 manifest 全部分组定义。
        samples（tuple[EvaluationSampleV1, ...]）表示完整样本。
        context（EvaluationDatasetContextV1）表示独立原生来源投影。
        assignments 表示每题已核验的来源和家族划分。

    返回:
        tuple[str, ...]: 缺少必需成员的具体覆盖代码；不会修改原分组。
    """
    inventory = _mapping(value, frozenset(_COHORTS))
    failures: list[str] = []
    members_by_code: dict[str, list[str]] = {}
    for sample in samples:
        for code in sample.cohort_codes:
            members_by_code.setdefault(code, []).append(sample.sample_ref)
    for dimension, members in _COHORTS.items():
        actual = _mapping(inventory[dimension], frozenset(members))
        for member in members:
            expected = tuple(members_by_code.get(f"{dimension}:{member}", ()))
            if _strings(actual[member], uuid=True) != expected:
                raise KnowledgeContractError("evaluation_cohort_inventory_mismatch")
            if not expected and not (dimension == "audience_kind" and member != context.audience_kind):
                failures.append(f"cohort_missing:{dimension}:{member}")
    source_by_ref = {source.source_object_ref: source for source in context.source_objects}
    for sample in samples:
        row = assignments[sample.sample_ref]
        refs = row.source_object_refs
        if not set(refs) <= source_by_ref.keys():
            raise KnowledgeContractError("evaluation_partition_source_missing")
        sources = [source_by_ref[ref] for ref in refs]
        if any(source.frozen_dataset_role != context.dataset_role for source in sources):
            raise KnowledgeContractError("evaluation_source_frozen_split_mismatch")
        families = tuple(sorted({source.source_family_ref for source in sources}))
        if row.source_family_refs != families:
            raise KnowledgeContractError("evaluation_partition_source_family_mismatch")
        formats = {code.removeprefix("file_format:") for code in sample.cohort_codes if code.startswith("file_format:")}
        if formats != {source.file_format for source in sources}:
            raise KnowledgeContractError("evaluation_source_format_cohort_mismatch")
        _check_sample_sources(sample, sources, development=context.dataset_role == "internal_development")
    if not any(sample.cross_space_refusal for sample in samples):
        failures.append("cross_space_refusal_sample_missing")
    return tuple(sorted(failures))


_QUALIFICATION_FIELDS = frozenset({
    "schema_version", "qualification_ref", "space_ref", "audience_kind", "dataset_identity_digest",
    "population_snapshot", "sampling_window", "sampling_method", "exclusion_inventory", "contamination_check",
    "near_duplicate_check", "total_sample_count", "source_object_format_counts", "query_route_counts",
    "authorization_state_counts", "evidence_condition_counts", "content_shape_counts", "status", "failure_codes",
    "qualified_at", "qualification_digest",
})


def _qualification(
    raw: bytes | None, manifest: Mapping[str, object], samples: tuple[EvaluationSampleV1, ...],
    context: EvaluationDatasetContextV1, assignments: Mapping[str, _SampleAssignment], partition_missing: bool,
) -> tuple[str, ...]:
    """检查原资格对象和真实计数，不因计数够数就证明权利、资料内容或查询计划、检索与访问、依据标准证据生成回答及端到端问答评测已经通过。

    参数:
        raw（bytes | None）表示原资格规范字节，合成数据只能为空。
        manifest（Mapping[str, object]）表示原清单。
        samples（tuple[EvaluationSampleV1, ...]）表示全部样本。
        context（EvaluationDatasetContextV1）表示独立来源总体。
        assignments 表示每题已核验的来源和家族划分。
        partition_missing（bool）表示缺少另一角色清单或尚未完成切分与近重复检查。

    返回:
        tuple[str, ...]: 从原字段和实际计数得到的资格失败集合。
    """
    if manifest["data_basis"] == "synthetic":
        if raw is not None:
            raise KnowledgeContractError("evaluation_synthetic_qualification_unexpected")
        return ("synthetic_data_only",)
    if raw is None:
        return ("representative_real_qualification_missing",)
    value = _signed(raw, _QUALIFICATION_FIELDS, "qualification_digest")
    if (value["schema_version"] != "kb.representative-real-dataset-qualification/1"
            or manifest["dataset_role"] != "version_evaluation"):
        raise KnowledgeContractError("evaluation_qualification_role_invalid")
    _uuid(value["qualification_ref"])
    _time(value["qualified_at"])
    failures: set[str] = set()
    if value["space_ref"] != context.space_ref or value["audience_kind"] != context.audience_kind:
        failures.add("space_mismatch")
    if value["dataset_identity_digest"] != manifest["dataset_identity_digest"]:
        failures.add("dataset_identity_mismatch")
    selected = {ref for row in assignments.values() for ref in row.source_object_refs}
    population = _mapping(value["population_snapshot"], frozenset({"formed_at", "source_object_refs"}))
    _time(population["formed_at"])
    if set(_strings(population["source_object_refs"], nonempty=True, uuid=True)) != {
        source.source_object_ref for source in context.source_objects
    }:
        failures.add("population_snapshot_invalid")
    window = _mapping(value["sampling_window"], frozenset({"start_at", "end_at", "business_rationale"}))
    if _time(window["start_at"]) >= _time(window["end_at"]):
        failures.add("sampling_window_invalid")
    _text(window["business_rationale"])
    method = _mapping(value["sampling_method"], frozenset({"method_code", "description", "frozen_at"}))
    _text(method["method_code"])
    _text(method["description"])
    if _time(method["frozen_at"]) > _time(manifest["created_at"]):
        failures.add("sampling_method_mismatch")
    exclusions: set[str] = set()
    for row in _array(value["exclusion_inventory"]):
        item = _mapping(row, frozenset({"source_object_ref", "reason_code"}))
        ref = _uuid(item["source_object_ref"])
        _text(item["reason_code"])
        if ref in exclusions:
            failures.add("exclusion_inventory_invalid")
        exclusions.add(ref)
    if exclusions != {source.source_object_ref for source in context.source_objects} - selected:
        failures.add("exclusion_inventory_invalid")
    contamination = _mapping(value["contamination_check"], frozenset({
        "checked_at", "method", "model_output_used", "prior_evaluation_output_used", "status",
    }))
    _time(contamination["checked_at"])
    _text(contamination["method"])
    if (contamination["model_output_used"] is not False or contamination["prior_evaluation_output_used"] is not False
            or contamination["status"] != "pass"):
        failures.add("contamination_check_failed")
    near = _mapping(value["near_duplicate_check"], frozenset({
        "checked_at", "counterpart_dataset_refs", "rules", "status",
    }))
    _time(near["checked_at"])
    rules = _mapping(manifest["split_and_near_duplicate_result"])["rules"]
    if (partition_missing or rules is None
            or _strings(near["counterpart_dataset_refs"], uuid=True) != context.counterpart_dataset_refs
            or canonical_json_bytes_v1(_mapping(near["rules"])) != canonical_json_bytes_v1(_mapping(rules))
            or near["status"] != "pass"):
        failures.add("near_duplicate_check_failed")
    format_counts = Counter(
        source.file_format for source in context.source_objects if source.source_object_ref in selected
    )
    route_counts = Counter(sample.expected_route.value for sample in samples)
    auth_counts = Counter(code.partition(":")[2] for sample in samples for code in sample.cohort_codes
                          if code.startswith("authorization_state:"))
    shape_counts = Counter(code.partition(":")[2] for sample in samples for code in sample.cohort_codes
                           if code.startswith("content_shape:"))
    conflicts = {ref for sample in samples for ref in sample.conflict_group_refs}
    evidence_counts = {"numeric": sum(bool(sample.numeric_tuples) for sample in samples), "conflict": len(conflicts)}
    counters: tuple[tuple[str, Mapping[str, int], Mapping[str, int]], ...] = (
        ("source_object_format_counts", {name: format_counts[name] for name in _FORMATS},
         {name: 10 for name in _FORMATS}),
        ("query_route_counts", {name: route_counts[name] for name in ("exact_identifier", "hybrid")},
         {"exact_identifier": 20, "hybrid": 60}),
        ("authorization_state_counts", {name: auth_counts[name] for name in _COHORTS["authorization_state"]},
         {"authorized": 30, "unauthorized": 20, "revoked": 10}),
        ("content_shape_counts", {name: shape_counts[name] for name in _COHORTS["content_shape"]},
         {name: 20 for name in _COHORTS["content_shape"]}),
        ("evidence_condition_counts", evidence_counts, {"numeric": 20, "conflict": 10}),
    )
    if type(value["total_sample_count"]) is not int or value["total_sample_count"] != len(samples):
        raise KnowledgeContractError("evaluation_qualification_count_mismatch")
    if len(samples) < 120:
        failures.add("total_sample_count_below_minimum")
    for field_name, actual, minimum in counters:
        declared = _mapping(value[field_name], frozenset(actual))
        if any(type(declared[name]) is not int or declared[name] != count for name, count in actual.items()):
            raise KnowledgeContractError("evaluation_qualification_count_mismatch")
        for name, limit in minimum.items():
            if actual[name] < limit:
                failures.add(f"{field_name.removesuffix('_counts')}_{name}_count_below_minimum")
    expected_failures = tuple(sorted(failures))
    if (_strings(value["failure_codes"]) != expected_failures
            or value["status"] != ("fail" if failures else "pass")):
        raise KnowledgeContractError("evaluation_qualification_result_mismatch")
    return expected_failures


type EvaluationDatasetObjectKindV1 = Literal["sample", "evidence_atom"]


class EvaluationDatasetLoaderV1:
    """按登记顺序接收原对象，供同步准备、归档和异步授权读取共用。"""

    def __init__(self, manifest_canonical_bytes: bytes, *, sample_refs: Collection[str], atom_refs: Collection[str],
                 qualification_canonical_bytes: bytes | None, expected_context: EvaluationDatasetContextV1,
                 counterpart_manifests: tuple[bytes, ...]) -> None:
        if type(expected_context) is not EvaluationDatasetContextV1 or type(counterpart_manifests) is not tuple:
            raise KnowledgeContractError("evaluation_dataset_context_invalid")
        manifest = _read_manifest(manifest_canonical_bytes)
        value = manifest.document
        context = expected_context
        if (value["space_ref"] != context.space_ref or value["audience_kind"] != context.audience_kind
                or value["dataset_role"] != context.dataset_role):
            raise KnowledgeContractError("evaluation_dataset_space_or_role_mismatch")
        if (value["source_dependencies_digest"] != context.source_dependencies_digest
                or manifest.governance_record_refs != context.governance_record_refs):
            raise KnowledgeContractError("evaluation_dataset_source_dependencies_mismatch")
        if (not manifest.samples or set(sample_refs) != manifest.samples.keys()
                or set(atom_refs) != manifest.atoms.keys()):
            raise KnowledgeContractError("evaluation_dataset_object_inventory_mismatch")
        self.manifest, self.context = manifest, context
        self._sources = _EvaluationSources(context)
        self.manifest_canonical_bytes, self.qualification = manifest_canonical_bytes, qualification_canonical_bytes
        self.counterparts = counterpart_manifests
        self.atoms: dict[str, EvaluationEvidenceAtomV1] = {}
        self.samples: list[EvaluationSampleV1] = []

    def add_atom(self, ref: str, raw: bytes) -> None:
        atom = _atom(raw, self._sources)
        if atom.evidence_atom_ref != ref or atom.evidence_atom_digest != self.manifest.atoms[ref]:
            raise KnowledgeContractError("evaluation_atom_reference_digest_mismatch")
        self.atoms[ref] = atom

    def add_sample(self, ref: str, raw: bytes) -> None:
        sample, digest = _sample(raw, self._sources, self.atoms)
        if sample.sample_ref != ref or digest != self.manifest.samples[ref]:
            raise KnowledgeContractError("evaluation_sample_reference_digest_mismatch")
        self.samples.append(sample)

    def load_samples(self, sample_objects: Mapping[str, bytes]) -> FrozenEvaluationDatasetV1:
        """全部证据已经登记后，按原顺序读取样本并核对整套资料。"""
        for ref in self.manifest.samples:
            self.add_sample(ref, sample_objects[ref])
        return self.finish()

    def finish(self) -> FrozenEvaluationDatasetV1:
        samples = tuple(self.samples)
        scenarios = self.manifest.scenarios
        used_scenarios = {sample.user_access_scenario_ref for sample in samples}
        if used_scenarios != {scenario.user_access_scenario_ref for scenario in scenarios}:
            raise KnowledgeContractError("evaluation_scenario_inventory_mismatch")
        assignments, missing = _cross_partition(self.manifest, self.counterparts, self.context)
        document = self.manifest.document
        coverage = _cohorts(document["cohort_inventory"], samples, self.context, assignments)
        qualification = _qualification(
            self.qualification, document, samples, self.context, assignments, bool(missing),
        )
        return FrozenEvaluationDatasetV1(
            self.manifest_canonical_bytes, samples, tuple(self.atoms.values()), self.qualification, qualification,
            tuple(sorted((*coverage, *missing))), scenarios, KnowledgeAudienceKind(self.context.audience_kind),
            self.context.use_context,
        )


def load_evaluation_dataset_v1(
    manifest_canonical_bytes: bytes, *, sample_objects: Mapping[str, bytes],
    evidence_atom_objects: Mapping[str, bytes], qualification_canonical_bytes: bytes | None,
    expected_context: EvaluationDatasetContextV1, counterpart_manifests: tuple[bytes, ...],
) -> FrozenEvaluationDatasetV1:
    """准备已取得的原字节；缺件或身份错配直接拒绝，不推定数据集合格。"""
    loader = EvaluationDatasetLoaderV1(
        manifest_canonical_bytes, sample_refs=sample_objects, atom_refs=evidence_atom_objects,
        qualification_canonical_bytes=qualification_canonical_bytes, expected_context=expected_context,
        counterpart_manifests=counterpart_manifests,
    )
    for ref in loader.manifest.atoms:
        loader.add_atom(ref, evidence_atom_objects[ref])
    return loader.load_samples(sample_objects)


async def load_evaluation_dataset_async_v1(
    manifest_canonical_bytes: bytes, *, sample_refs: Collection[str], atom_refs: Collection[str],
    read_object: Callable[[EvaluationDatasetObjectKindV1, str], Awaitable[bytes]],
    qualification_canonical_bytes: bytes | None, expected_context: EvaluationDatasetContextV1,
    counterpart_manifests: tuple[bytes, ...],
) -> FrozenEvaluationDatasetV1:
    """每次只等待一个对象的当前授权读取；不启动线程事件循环或预先收集整包正文。"""
    loader = EvaluationDatasetLoaderV1(
        manifest_canonical_bytes, sample_refs=sample_refs, atom_refs=atom_refs,
        qualification_canonical_bytes=qualification_canonical_bytes, expected_context=expected_context,
        counterpart_manifests=counterpart_manifests,
    )
    for ref in loader.manifest.atoms:
        loader.add_atom(ref, await read_object("evidence_atom", ref))
    for ref in loader.manifest.samples:
        loader.add_sample(ref, await read_object("sample", ref))
    return loader.finish()
