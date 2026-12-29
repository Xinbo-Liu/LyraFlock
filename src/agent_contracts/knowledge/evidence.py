"""证据身份、绑定、定位、冲突事实与原文生成输入合同。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal

from agent_contracts.foundation.numeric import source_decimal_at_v1
from agent_contracts.knowledge._validation import (
    _citation,
    _decimal,
    _digest,
    _nfc_text,
    _option_identity,
    _public_label,
    _reference,
    _reference_tuple,
    _require_digest,
    _schema_one,
    _uint64,
    _utc,
)
from agent_contracts.knowledge.context import _EphemeralKnowledgeValue
from agent_contracts.knowledge.embedded_workbook import EmbeddedWorkbookOriginV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan


def evidence_fact_references_v1(evidence_unit_ref: str, content_digest: str) -> tuple[str, ...]:
    """原证据引用由单元与原正文摘要纯派生，查询、分析和报告共用同一身份算法。"""
    identity = {"schema_version": 1, "evidence_unit_ref": evidence_unit_ref, "content_digest": content_digest}
    return ("evidence." + hashlib.sha256(canonical_json_bytes_v1(identity)).hexdigest(),)

@dataclass(frozen=True, slots=True)
class ByteRangeV1:
    """规范正文中的半开字节区间；是否对齐 UTF-8 码点由实际正文读取者核验。

    字段:
        start_byte（int）表示从零开始的 uint64 起点。
        end_byte_exclusive（int）表示严格大于起点的 uint64 终点，不包含该字节。
    """

    start_byte: int
    end_byte_exclusive: int

    def __post_init__(self) -> None:
        """拒绝负数、布尔值、溢出与空区间，不接收切片或二元素数组。"""
        _uint64(self.start_byte, "start_byte")
        _uint64(self.end_byte_exclusive, "end_byte_exclusive", minimum=1)
        if self.end_byte_exclusive <= self.start_byte:
            raise KnowledgeContractError("knowledge_byte_range_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeContentBindingV1(_EphemeralKnowledgeValue):
    """采用查询证据前待重新核对的完整证据身份，不包含正文、许可或读取能力。

    字段:
        material_ref（str）表示查询曾经完整核对的材料 UUIDv7。
        evidence_unit_ref（str）表示对应的完整证据单元 UUIDv7。
        content_digest（str）表示该证据单元的完整正文 SHA-256。
        byte_range（ByteRangeV1）表示目录记录中的完整证据字节范围。
    """

    material_ref: str
    evidence_unit_ref: str
    content_digest: str
    byte_range: ByteRangeV1

    def __post_init__(self) -> None:
        """只验证身份格式和不可变区间，不能据此判定材料可读。"""
        require_uuidv7_v1(self.material_ref, field_name="material_ref")
        require_uuidv7_v1(self.evidence_unit_ref, field_name="evidence_unit_ref")
        _require_digest(self.content_digest)
        if type(self.byte_range) is not ByteRangeV1:
            raise KnowledgeContractError("knowledge_content_binding_range_invalid")

@dataclass(frozen=True, slots=True)
class AuthorizedDisambiguationOptionV1:
    """通过当前授权后形成的公开选项值；自身不是可复用的选项授权令牌。

    字段:
        display_ordinal（int）表示当前消息中从一开始的连续展示序号。
        public_option_id（str）固定为 choice-N，仅供当前消息渲染。
        display_label（str）表示治理确认的公开标识，不含内部路径或控制字符。
        qualifier_label（str | None）表示治理确认且足以区分同名项的公开限定语。
        resubmission_text（str）表示可作为新问题重新分类和授权的完整精确标识。
    """

    display_ordinal: int
    public_option_id: str
    display_label: str
    qualifier_label: str | None
    resubmission_text: str

    def __post_init__(self) -> None:
        """拒绝内部标识、非规范公开文本和仅用序号代称的重新查询值。"""
        _option_identity(self.display_ordinal, self.public_option_id)
        _public_label(self.display_label, maximum=80)
        if self.qualifier_label is not None:
            _public_label(self.qualifier_label, maximum=120)
        _public_label(self.resubmission_text, maximum=200)
        if re.fullmatch(r"choice-[0-9]+", self.resubmission_text) is not None:
            raise KnowledgeContractError("knowledge_option_resubmission_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeDisambiguationBindingV1(_EphemeralKnowledgeValue):
    """公开消歧选项与内部材料的本次只读关联；后续点击仍必须重新查询。

    字段:
        display_ordinal（int）表示与公开数组同序的展示序号。
        public_option_id（str）表示与公开选项逐字一致的 choice-N。
        source_ref（str）表示同一空间的来源 UUIDv7。
        source_version_ref（str）表示当前选项对应的来源版本 UUIDv7。
        material_ref（str）表示采用公开选项前须重新核对的材料 UUIDv7。
        identifier_alias_ref（str）表示须重新核对的标识别名 UUIDv7。
    """

    display_ordinal: int
    public_option_id: str
    source_ref: str
    source_version_ref: str
    material_ref: str
    identifier_alias_ref: str

    def __post_init__(self) -> None:
        """验证固定公开序号及内部引用，不读取别名或授予后续访问权。"""
        _option_identity(self.display_ordinal, self.public_option_id)
        for name in ("source_ref", "source_version_ref", "material_ref", "identifier_alias_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeFinalizationBasisV1(_EphemeralKnowledgeValue):
    """采用原查询证据或消歧选项前重核的范围、材料与内容绑定；不授予访问许可。

    字段:
        query_plan（KnowledgeQueryPlan）表示实际执行的同一不可变计划实例。
        checked_material_refs（tuple[str, ...]）表示原查询整批授权核对的完整排序去重材料集合。
        content_bindings（tuple[KnowledgeContentBindingV1, ...]）表示全部原允许正文对象，不能缩为引用子集。
        disambiguation_bindings（tuple[KnowledgeDisambiguationBindingV1, ...]）表示按公开选项同序保存的完整消歧关联。
    """

    query_plan: KnowledgeQueryPlan
    checked_material_refs: tuple[str, ...]
    content_bindings: tuple[KnowledgeContentBindingV1, ...]
    disambiguation_bindings: tuple[KnowledgeDisambiguationBindingV1, ...]

    def __post_init__(self) -> None:
        """只核对不可变集合和所属关系；采用原证据或选项前仍须重验全部已绑定材料。"""
        if type(self.query_plan) is not KnowledgeQueryPlan:
            raise KnowledgeContractError("knowledge_finalization_plan_invalid")
        if type(self.checked_material_refs) is not tuple or not self.checked_material_refs:
            raise KnowledgeContractError("knowledge_finalization_materials_invalid")
        for reference in self.checked_material_refs:
            require_uuidv7_v1(reference, field_name="checked_material_ref")
        if tuple(sorted(set(self.checked_material_refs))) != self.checked_material_refs:
            raise KnowledgeContractError("knowledge_finalization_materials_not_canonical")
        if self.query_plan.material_refs_filter and not set(self.checked_material_refs) <= set(
            self.query_plan.material_refs_filter
        ):
            raise KnowledgeContractError("knowledge_finalization_material_filter_mismatch")
        if type(self.content_bindings) is not tuple or type(self.disambiguation_bindings) is not tuple:
            raise KnowledgeContractError("knowledge_finalization_bindings_invalid")
        if bool(self.content_bindings) == bool(self.disambiguation_bindings):
            raise KnowledgeContractError("knowledge_finalization_action_mismatch")
        seen: set[str] = set()
        for content in self.content_bindings:
            if type(content) is not KnowledgeContentBindingV1 or content.material_ref not in self.checked_material_refs:
                raise KnowledgeContractError("knowledge_finalization_material_mismatch")
            if content.evidence_unit_ref in seen:
                raise KnowledgeContractError("knowledge_finalization_duplicate_evidence")
            seen.add(content.evidence_unit_ref)
        if self.disambiguation_bindings:
            if not 2 <= len(self.disambiguation_bindings) <= 20:
                raise KnowledgeContractError("knowledge_finalization_options_invalid")
            materials: list[str] = []
            for index, option in enumerate(self.disambiguation_bindings, 1):
                if (
                    type(option) is not KnowledgeDisambiguationBindingV1
                    or option.display_ordinal != index
                    or option.material_ref not in self.checked_material_refs
                ):
                    raise KnowledgeContractError("knowledge_finalization_option_mismatch")
                materials.append(option.material_ref)
            if sorted(set(materials)) != materials:
                raise KnowledgeContractError("knowledge_finalization_options_not_canonical")

    @property
    def bound_material_refs(self) -> tuple[str, ...]:
        """返回全部获准读取或进入消歧选项的材料；不把已拒绝候选当成提交依据。"""
        return tuple(
            sorted(
                {item.material_ref for item in self.content_bindings}
                | {item.material_ref for item in self.disambiguation_bindings}
            )
        )

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeConflictCandidateV1:
    """获授权冲突版本的来源身份与原文定位，不包含正文或读取能力。"""

    source_ref: str
    source_version_ref: str
    material_ref: str
    evidence_unit_ref: str
    source_label: str
    version_label: str
    locator: EvidenceLocatorV1

    def __post_init__(self) -> None:
        """只接受当前结果所授权绑定的材料与稳定定位，不把引用本身当成权限。"""
        for name in ("source_ref", "source_version_ref", "material_ref", "evidence_unit_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        _public_label(self.source_label, maximum=80)
        _public_label(self.version_label, maximum=48)
        if type(self.locator) is not EvidenceLocatorV1:
            raise KnowledgeContractError("knowledge_conflict_locator_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeSourceConflictV1:
    """一个来源冲突关系及各个当前可读版本的有限原文定位。"""

    conflict_group_ref: str
    candidates: tuple[KnowledgeConflictCandidateV1, ...]

    def __post_init__(self) -> None:
        """要求至少两个不同的冲突版本，候选按版本引用规范排序。"""
        require_uuidv7_v1(self.conflict_group_ref, field_name="conflict_group_ref")
        if type(self.candidates) is not tuple or not 2 <= len(self.candidates) <= 20:
            raise KnowledgeContractError("knowledge_conflict_candidates_invalid")
        if any(type(item) is not KnowledgeConflictCandidateV1 for item in self.candidates):
            raise KnowledgeContractError("knowledge_conflict_candidate_invalid")
        version_refs = tuple(item.source_version_ref for item in self.candidates)
        if tuple(sorted(set(version_refs))) != version_refs:
            raise KnowledgeContractError("knowledge_conflict_candidates_not_canonical")

@dataclass(frozen=True, slots=True, init=False, repr=False)
class EvidenceLocatorV1:
    """规范内容节点的稳定定位，以规范字节保存，避免可变字典改变既有证据身份。"""

    _canonical: bytes

    def __init__(self, value: Mapping[str, object]) -> None:
        """核验节点、正文范围和可选嵌入工作簿来源，不接受未知属性。

        参数:
            value（Mapping[str, object]）表示从规范结构重建的定位，不是公开引用标签。
        """
        if not isinstance(value, Mapping):
            raise KnowledgeContractError("knowledge_locator_invalid")
        kind = value.get("locator_kind")
        optional = {"embedded_workbook"} if "embedded_workbook" in value else set()
        if (not isinstance(kind, str) or kind != "canonical_node"
                or set(value) != {"locator_kind", "node_ordinal", "node_path", "byte_range"} | optional):
            raise KnowledgeContractError("knowledge_locator_fields_invalid")
        ordinal, path, byte_range = value["node_ordinal"], value["node_path"], value["byte_range"]
        if type(ordinal) is not int or not 1 <= ordinal < 1 << 32:
            raise KnowledgeContractError("knowledge_locator_ordinal_invalid")
        if not isinstance(path, tuple | list) or not path:
            raise KnowledgeContractError("knowledge_locator_path_invalid")
        for segment in path:
            _nfc_text(segment, field_name="knowledge_locator_path", forbid_controls=True)
        if type(byte_range) is not ByteRangeV1:
            raise KnowledgeContractError("knowledge_locator_byte_range_invalid")
        canonical: dict[str, object] = {
            "locator_kind": "canonical_node", "node_ordinal": ordinal,
            "node_path": tuple(path), "byte_range": _byte_range_object(byte_range),
        }
        if optional:
            canonical["embedded_workbook"] = EmbeddedWorkbookOriginV1.from_object(
                value["embedded_workbook"],
            ).to_object()
        object.__setattr__(self, "_canonical", canonical_json_bytes_v1(canonical))

    def to_object(self) -> Mapping[str, object]:
        """返回独立定位投影，调用方修改其字典或数组不能改写本对象。

        返回:
            Mapping[str, object]: 内容节点的完整规范定位投影。
        """
        return decode_canonical_json_object_v1(self._canonical, field_name="evidence_locator")

@dataclass(frozen=True, slots=True)
class BusinessTimeContextV1:
    """原资料业务时间与访问期限分别表达；业务日期只供分析，不能替代权利或 ACL 判断。"""

    business_effective_at: datetime | None
    business_timezone: str
    valid_through: datetime | None

    def __post_init__(self) -> None:
        """只接受明确 UTC 时间和可解析的 IANA 时区，不从本机时间补值。"""
        if self.business_effective_at is not None:
            _utc(self.business_effective_at)
        if self.valid_through is not None:
            _utc(self.valid_through)
        # 中立 DTO 只验证注册键语法；实际区域存在性由已锁定的 tzdb 制品核验。
        if (
            not isinstance(self.business_timezone, str)
            or re.fullmatch(r"[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)*", self.business_timezone) is None
            or any(part in {".", ".."} for part in self.business_timezone.split("/"))
        ):
            raise KnowledgeContractError("knowledge_business_timezone_invalid")

@dataclass(frozen=True, slots=True)
class EvidenceRankingV1:
    """仅保存该条证据的精确排名或混合排名，不携带其他命中和浮点分数。"""

    exact_rank: int | None
    lexical_rank: int | None
    dense_rank: int | None
    fused_rank: int | None
    rrf_score_decimal: str | None

    def __post_init__(self) -> None:
        """精确路由固定第一名；混合路由至少有一个通道且具有完整融合结果。"""
        for rank in (self.exact_rank, self.lexical_rank, self.dense_rank, self.fused_rank):
            if rank is not None and (type(rank) is not int or not 1 <= rank < 1 << 32):
                raise KnowledgeContractError("knowledge_ranking_invalid")
        if self.exact_rank is not None:
            if self.exact_rank != 1 or any(
                value is not None
                for value in (self.lexical_rank, self.dense_rank, self.fused_rank, self.rrf_score_decimal)
            ):
                raise KnowledgeContractError("knowledge_ranking_route_invalid")
        elif (
            self.fused_rank is None
            or self.rrf_score_decimal is None
            or (self.lexical_rank is None and self.dense_rank is None)
        ):
            raise KnowledgeContractError("knowledge_ranking_route_invalid")
        else:
            _decimal(self.rrf_score_decimal)
            if Decimal(self.rrf_score_decimal) <= 0:
                raise KnowledgeContractError("knowledge_ranking_score_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class Evidence:
    """已核授权、摘要和定位的存储单元；正文完整不代表表格上下文完整。

    requires_context 标明须回读原文的定位片段；本值不授予后续读取权限。
    """

    citation_id: str
    evidence_unit_ref: str
    source_ref: str
    source_version_ref: str
    source_label: str
    version_label: str
    material_ref: str
    material_kind: Literal["prose", "table"]
    classification_ref: str
    business_time: BusinessTimeContextV1
    locator: EvidenceLocatorV1
    content: str
    content_digest: str
    evidence_fact_refs: tuple[str, ...]
    ranking: EvidenceRankingV1 | None
    requires_context: bool = False

    def __post_init__(self) -> None:
        """核对完整正文摘要和固定身份，不对正文裁剪、Unicode 修补或重新授权。"""
        _citation(self.citation_id)
        for name in ("evidence_unit_ref", "source_ref", "source_version_ref", "material_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        _public_label(self.source_label, maximum=80)
        _public_label(self.version_label, maximum=48)
        material_kind: object = self.material_kind
        if type(material_kind) is not str or material_kind not in {"prose", "table"}:
            raise KnowledgeContractError("knowledge_evidence_material_kind_invalid")
        if self.classification_ref not in {"public", "internal", "internal_confidential"}:
            raise KnowledgeContractError("knowledge_evidence_classification_invalid")
        if (
            type(self.business_time) is not BusinessTimeContextV1
            or type(self.locator) is not EvidenceLocatorV1
            or (self.ranking is not None and type(self.ranking) is not EvidenceRankingV1)
        ):
            raise KnowledgeContractError("knowledge_evidence_components_invalid")
        _nfc_text(self.content, field_name="knowledge_evidence_content")
        _require_digest(self.content_digest)
        if "sha256:" + hashlib.sha256(self.content.encode("utf-8")).hexdigest() != self.content_digest:
            raise KnowledgeContractError("knowledge_evidence_content_digest_mismatch")
        _reference_tuple(self.evidence_fact_refs, "evidence_fact_refs")
        if type(self.requires_context) is not bool:
            raise KnowledgeContractError("knowledge_evidence_context_flag_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class EvidenceBundle:
    """最多二十条、8192令牌的内部证据包；来源名额由装包器分配，摘要不包含自身。"""

    query_plan_digest: str
    evidence: tuple[Evidence, ...]
    total_tokens: int
    schema_version: int = 1
    source_count: int = field(init=False)
    bundle_digest: str = field(init=False)

    def __post_init__(self) -> None:
        """核对来源、顺序和引用唯一性；令牌数必须由冻结 tokenizer 的装包者实际取得。"""
        _schema_one(self.schema_version)
        _require_digest(self.query_plan_digest)
        if type(self.evidence) is not tuple or not 1 <= len(self.evidence) <= 20:
            raise KnowledgeContractError("knowledge_bundle_size_invalid")
        if type(self.total_tokens) is not int or not 1 <= self.total_tokens <= 8192:
            raise KnowledgeContractError("knowledge_bundle_tokens_invalid")
        seen: set[str] = set()
        sources: dict[str, int] = {}
        for index, item in enumerate(self.evidence, 1):
            if type(item) is not Evidence or item.citation_id != f"CIT-{index:02}" or item.evidence_unit_ref in seen:
                raise KnowledgeContractError("knowledge_bundle_evidence_order_invalid")
            seen.add(item.evidence_unit_ref)
            sources[item.source_ref] = sources.get(item.source_ref, 0) + 1
        object.__setattr__(self, "source_count", len(sources))
        object.__setattr__(self, "bundle_digest", _digest(_bundle_object(self, include_digest=False)))

@dataclass(frozen=True, slots=True, repr=False)
class NumericFactCandidateV1:
    """授权原文中的实际数值及位置；上下文沿原证据读取，不冒充完整业务语义。"""

    fact_id: str
    value_decimal: str
    evidence_fact_ref: str
    value_byte_range: ByteRangeV1
    citation_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        """只核引用、原值和位置类型；生成输入进一步核对实际证据正文。"""
        for name in ("fact_id", "evidence_fact_ref"):
            _reference(getattr(self, name), name)
        _decimal(self.value_decimal)
        if type(self.value_byte_range) is not ByteRangeV1:
            raise KnowledgeContractError("knowledge_numeric_position_invalid")
        _citations(self.citation_ids)

@dataclass(frozen=True, slots=True, repr=False)
class GroundedGenerationInputV1:
    """知识查询的四字段资料容器，不包含成员访问快照、评测真值、提示配置或读取能力。"""

    query_text: str
    evidence_bundle: EvidenceBundle
    numeric_fact_candidates: tuple[NumericFactCandidateV1, ...]
    schema_version: int = 1

    def __post_init__(self) -> None:
        """核对完整证据与唯一事实引用，不从字符串、模型结果或外部文本补充证据。"""
        _schema_one(self.schema_version)
        _nfc_text(self.query_text, field_name="knowledge_generation_query")
        if type(self.evidence_bundle) is not EvidenceBundle or type(self.numeric_fact_candidates) is not tuple:
            raise KnowledgeContractError("knowledge_generation_input_invalid")
        citations = {item.citation_id: item for item in self.evidence_bundle.evidence}
        contents = {ref: item.content.encode("utf-8") for ref, item in citations.items()}
        seen: set[str] = set()
        for fact in self.numeric_fact_candidates:
            if (
                type(fact) is not NumericFactCandidateV1
                or fact.fact_id in seen
                or not set(fact.citation_ids) <= citations.keys()
            ):
                raise KnowledgeContractError("knowledge_generation_fact_binding_invalid")
            matches = [
                citations[ref]
                for ref in fact.citation_ids
                if fact.evidence_fact_ref in citations[ref].evidence_fact_refs
            ]
            if len(matches) != 1 or len(fact.citation_ids) != 1:
                raise KnowledgeContractError("knowledge_generation_fact_binding_invalid")
            body = contents[matches[0].citation_id]
            start, end = fact.value_byte_range.start_byte, fact.value_byte_range.end_byte_exclusive
            if source_decimal_at_v1(body, start, end) != fact.value_decimal:
                raise KnowledgeContractError("knowledge_numeric_source_value_mismatch")
            seen.add(fact.fact_id)

    def canonical_bytes(self) -> bytes:
        """形成资料容器的规范字节，保留原证据和数值事实的绑定。

        返回:
            bytes: 四字段资料容器的规范字节，未加入评测答案或提供方参数。
        """
        return canonical_json_bytes_v1(_generation_object(self))

def _generation_object(generation: GroundedGenerationInputV1) -> dict[str, object]:
    """按固定字段编码知识读取的内部资料输入以计算规范摘要；不含评分、预期状态或提交依据。"""
    return {
        "schema_version": generation.schema_version,
        "query_text": generation.query_text,
        "evidence_bundle": _bundle_object(generation.evidence_bundle, include_digest=True),
        "numeric_fact_candidates": tuple(_numeric_fact_object(fact) for fact in generation.numeric_fact_candidates),
    }

def _numeric_fact_object(fact: NumericFactCandidateV1) -> dict[str, object]:
    """保留完整原值与相对证据的位置；实体、单位和期间只能按原文解释。"""
    return {
        "fact_id": fact.fact_id,
        "value_decimal": fact.value_decimal,
        "evidence_fact_ref": fact.evidence_fact_ref,
        "value_byte_range": {
            "start_byte": fact.value_byte_range.start_byte,
            "end_byte_exclusive": fact.value_byte_range.end_byte_exclusive,
        },
        "citation_ids": fact.citation_ids,
    }

def _citations(values: tuple[str, ...]) -> None:
    """引用集合必须非空、无重复，并保持证据包中的公开序号顺序。"""
    if type(values) is not tuple or not values or tuple(sorted(set(values))) != values:
        raise KnowledgeContractError("knowledge_citations_invalid")
    for value in values:
        _citation(value)

def _evidence_object(evidence: Evidence) -> dict[str, object]:
    """为知识生成输入容器和内部结果摘要投影证据，不作为公开响应序列化器。"""
    return {
        "citation_id": evidence.citation_id,
        "evidence_unit_ref": evidence.evidence_unit_ref,
        "source_ref": evidence.source_ref,
        "source_version_ref": evidence.source_version_ref,
        "source_label": evidence.source_label,
        "version_label": evidence.version_label,
        "material_ref": evidence.material_ref,
        "material_kind": evidence.material_kind,
        "classification_ref": evidence.classification_ref,
        "business_time": {
            "business_effective_at": None
            if evidence.business_time.business_effective_at is None
            else _utc(evidence.business_time.business_effective_at),
            "business_timezone": evidence.business_time.business_timezone,
            "valid_through": (None if evidence.business_time.valid_through is None else
                              _utc(evidence.business_time.valid_through)),
        },
        "locator": evidence.locator.to_object(),
        "content": evidence.content,
        "content_digest": evidence.content_digest,
        "evidence_fact_refs": evidence.evidence_fact_refs,
        "requires_context": evidence.requires_context,
        "ranking": None
        if evidence.ranking is None
        else {
            "exact_rank": evidence.ranking.exact_rank,
            "lexical_rank": evidence.ranking.lexical_rank,
            "dense_rank": evidence.ranking.dense_rank,
            "fused_rank": evidence.ranking.fused_rank,
            "rrf_score_decimal": evidence.ranking.rrf_score_decimal,
        },
    }

def _bundle_object(bundle: EvidenceBundle, *, include_digest: bool) -> dict[str, object]:
    """保留有序证据及完整显式空值；计算包自身摘要时只排除 bundle_digest。"""
    value: dict[str, object] = {
        "schema_version": bundle.schema_version,
        "query_plan_digest": bundle.query_plan_digest,
        "evidence": tuple(_evidence_object(item) for item in bundle.evidence),
        "total_tokens": bundle.total_tokens,
        "source_count": bundle.source_count,
    }
    if include_digest:
        value["bundle_digest"] = bundle.bundle_digest
    return value

def _byte_range_object(value: ByteRangeV1) -> dict[str, object]:
    """按共享 uint64 规则绑定完整半开字节区间。"""
    return {"start_byte": str(value.start_byte), "end_byte_exclusive": str(value.end_byte_exclusive)}
