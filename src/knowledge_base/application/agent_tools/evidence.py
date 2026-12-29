"""把已核授权的原检索证据投影为任务观察，供业务任务与评测共用。"""

from __future__ import annotations

import json
import re

from pydantic import JsonValue, TypeAdapter

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1, KnowledgeAnalysisRangeV1
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.evidence import (
    AuthorizedDisambiguationOptionV1,
    Evidence,
    EvidenceBundle,
    GroundedGenerationInputV1,
    KnowledgeSourceConflictV1,
)
from agent_contracts.knowledge.reauthorization import (
    KnowledgeHistoricalDisambiguationBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.knowledge.table import is_canonical_table_text_v1, iter_table_row_frames_v1
from agent_contracts.knowledge.table_reading import parsed_table_row_reading_v1
from agent_contracts.tasks.models import SourceCitation, TaskObservation
from agent_contracts.tasks.sources import DocumentSourceBinding, EvidenceSourceBinding, TaskSourceBinding
from knowledge_base.domain.analysis.source_numbers import is_visual_interpretation_v1

_JSON_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


def search_disambiguation_observation(
    options: tuple[AuthorizedDisambiguationOptionV1, ...],
    allowed: KnowledgeReauthorizationResultV1,
    scope: KnowledgeScopeV1,
) -> TaskObservation:
    """把逐项重核的候选定位交给模型继续取证；选项元数据不是正文或后续读取许可。"""
    if (
        allowed.status is not KnowledgeReauthorizationStatus.ALLOWED
        or not 2 <= len(options) <= 20
        or len(options) != len(allowed.disambiguation_bindings)
        or any(
            (option.display_ordinal, option.public_option_id) != (binding.display_ordinal, binding.public_option_id)
            for option, binding in zip(options, allowed.disambiguation_bindings, strict=True)
        )
    ):
        raise ValueError("search_disambiguation_binding_mismatch")
    targets = tuple(
        KnowledgeHistoricalDisambiguationBindingV1(
            KnowledgeHistoricalMaterialBindingV1(
                item.material.source_ref,
                item.material.source_version_ref,
                item.material.material_ref,
                item.material.acl_policy,
            ),
            item.display_ordinal,
            item.public_option_id,
            item.identifier_alias_ref,
        )
        for item in allowed.disambiguation_bindings
    )
    assert allowed.current_access_revision is not None
    group = KnowledgeDependencyGroupV1(
        scope, allowed.space_ref, allowed.knowledge_version_ref, allowed.current_access_revision, targets
    )
    return TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text="当前标识对应多个已授权来源，以下为各候选的公开限定语及原来源定位；尚未读取候选正文。",
        data={
            "query_status": "disambiguation_required",
            "options": [
                {
                    "display_ordinal": option.display_ordinal,
                    "public_option_id": option.public_option_id,
                    "label": option.display_label,
                    "qualifier": option.qualifier_label,
                    "query": option.resubmission_text,
                    "source_ref": binding.material.source_ref,
                    "source_version_ref": binding.material.source_version_ref,
                    "material_ref": binding.material.material_ref,
                    "space_ref": allowed.space_ref,
                    "source_label": binding.material.source_label,
                    "version_label": binding.material.version_label,
                    "business_effective_at": None
                    if binding.material.business_effective_at is None
                    else binding.material.business_effective_at.isoformat(),
                    "business_timezone": binding.material.business_timezone,
                }
                for option, binding in zip(options, allowed.disambiguation_bindings, strict=True)
            ],
        },
        limitations=("候选元数据只用于定位，不是原文或授权凭据；后续检索、读取和采用仍须核当前权限。",),
        source_bindings=(EvidenceSourceBinding.from_group(group),),
        source_refs=tuple(dict.fromkeys(item.material.source_ref for item in allowed.disambiguation_bindings)),
    )


def _preview_terms(text: str) -> set[str]:
    """截断前比较原词和相邻汉字，不拆分编号、日期和小数。"""
    terms = {word.casefold() for word in (item.rstrip(".") for item in re.findall(r"[A-Za-z0-9_+./-]+", text))
             if 2 <= len(word) <= 128 and any(c.isalnum() for c in word)}
    for phrase in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(phrase[n:n + 2] for n in range(len(phrase) - 1))
    return terms


def _row_values(frame: dict[str, object]) -> set[str]:
    """只比较原行的单元格文字，排除复用表头、坐标与格式代码。"""
    cells = frame["cells"]
    assert isinstance(cells, list)
    return {cell[1].strip().casefold() for cell in cells}


def _preview_order(evidence: tuple[Evidence, ...], query: str) -> tuple[Evidence, ...]:
    """只在已授权候选中为短预览保留整格标识或覆盖问题用词的段落，同分沿用检索顺序。"""
    terms = _preview_terms(query)
    identifiers = {term for term in terms if any(c.isdigit() for c in term)}
    if not terms:
        return evidence

    def priority(item: Evidence) -> tuple[bool, int, bool]:
        if item.requires_context:
            return False, 0, False
        if item.material_kind == "table" and is_canonical_table_text_v1(item.content):
            values = {v for _, _, frame in iter_table_row_frames_v1(item.content) for v in _row_values(frame)}
            return bool(identifiers & values), len(terms & _preview_terms("\n".join(values))), True
        # 非表格原文只预览前缀。不可用远端未展示区域的内容替当前片段提权。
        # 相同标签的提字与视觉解释可能同时命中。相同相关度下优先展示能直接引用的文字。
        return False, len(terms & _preview_terms(item.content[:16000])), not is_visual_interpretation_v1(item.locator)

    return tuple(sorted(evidence, key=priority, reverse=True))


def search_evidence_observation(
    bundle: EvidenceBundle,
    generation: GroundedGenerationInputV1 | None,
    allowed: KnowledgeReauthorizationResultV1,
    scope: KnowledgeScopeV1,
    step_ref: str,
    *,
    per_source_limit: int | None = None,
) -> TaskObservation:
    """用已核原引用和当前授权生成观察；普通单元提供摘录，待回读片段只提供定位。"""
    selected = bundle.evidence
    if per_source_limit is not None:
        if generation is not None:
            selected = _preview_order(selected, generation.query_text)
        # 完整候选集与授权不变，多个来源交错时各自独立计数。
        counts: dict[tuple[str, str], int] = {}
        ranked: list[Evidence] = []
        for item in selected:
            key = (item.source_ref, item.source_version_ref)
            count = counts.get(key, 0)
            if count < per_source_limit:
                ranked.append(item)
                counts[key] = count + 1
        selected = tuple(ranked)
    originals = {item.evidence_unit_ref: item for item in allowed.evidence_bindings}
    # 普通正文可截取前缀；完整表格先解码，无法容纳原行组时只保留回读位置。
    excerpt_limit = min(16000, 56000 // len(selected))
    citations_list: list[SourceCitation] = []
    views: list[JsonValue] = []
    citation_windows: dict[str, tuple[int, int]] = {}
    for index, item in enumerate(selected, 1):
        readable = item.content
        sheet: str | None = None
        row: int | None = None
        encoded_table = (not item.requires_context and item.material_kind == "table"
                         and is_canonical_table_text_v1(item.content))
        cell_ranges: tuple[tuple[str, int, int], ...] = ()
        if encoded_table:
            frames = tuple(iter_table_row_frames_v1(item.content))
            readings = [parsed_table_row_reading_v1(frame) for _, _, frame in frames]
            readable = "\n\n".join(reading.text for reading in readings)
            if len(readings) == 1 and readings[0].single_row:
                cell_ranges = readings[0].cell_text_ranges
            first = frames[0][2]
            original_sheet, original_row = first["sheet"], first["row_start"]
            assert isinstance(original_sheet, str) and type(original_row) is int
            sheet, row = original_sheet, original_row
        requires_context = item.requires_context or encoded_table and len(readable) > excerpt_limit
        content = None if requires_context else readable[:excerpt_limit]
        interpretation = is_visual_interpretation_v1(item.locator)
        # 数值位置属于原存储字节：完整表格覆盖原单元，未交付的表格没有可采用窗口。
        visible_end = len(item.content) if encoded_table and content is not None else len(content or "")
        citation_windows[item.citation_id] = (0, 0 if interpretation else visible_end)
        citations_list.append(SourceCitation(
            citation_id=f"{step_ref}:{index}",
            source_ref=item.source_ref,
            source_version_ref=item.source_version_ref,
            source_label=item.source_label,
            space_ref=allowed.space_ref,
            locator=json.dumps(item.locator.to_object(), ensure_ascii=False),
            quote=None if interpretation else content,
            interpretation=content if interpretation else None,
            requires_context=requires_context,
            sheet=sheet, row=row,
            content_digest=item.content_digest,
            version_label=item.version_label,
            business_effective_at=None
            if item.business_time.business_effective_at is None
            else item.business_time.business_effective_at.isoformat(),
            business_timezone=item.business_time.business_timezone,
        ))
        view: dict[str, JsonValue] = {
            "citation_id": citations_list[-1].citation_id,
            "included_characters": len(content or ""),
            "omitted_characters": len(readable) - len(content or ""),
            "requires_context": requires_context,
        }
        if sheet and content is not None and not interpretation:
            view["row_cells"] = [list(cell) for cell in cell_ranges]
        views.append(view)
    citations = tuple(citations_list)
    bindings: list[TaskSourceBinding] = []
    for start in range(0, len(selected), 12):
        targets = []
        for index, evidence in enumerate(selected[start : start + 12], 1):
            current = originals[evidence.evidence_unit_ref]
            material = current.material
            targets.append(
                KnowledgeHistoricalEvidenceBindingV1(
                    KnowledgeHistoricalMaterialBindingV1(
                        material.source_ref, material.source_version_ref, material.material_ref, material.acl_policy
                    ),
                    index,
                    f"CIT-{index:02}",
                    current.evidence_unit_ref,
                    current.unit_identity_digest,
                )
            )
        assert allowed.current_access_revision is not None
        group = KnowledgeDependencyGroupV1(
            scope, allowed.space_ref, allowed.knowledge_version_ref, allowed.current_access_revision, tuple(targets)
        )
        bindings.append(EvidenceSourceBinding.from_group(group))
    return TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text="检索材料见 citations；模型解读与可读材料摘录分别保留，"
             "需要表格上下文或邻接内容时，以 citation_id 定位读取。"
             + ("本次已限制各来源展示的片段数，省略 per_source_limit 可检索其他依据。"
                if len(selected) < len(bundle.evidence) else ""),
        citations=citations,
        source_bindings=tuple(bindings),
        source_refs=tuple(dict.fromkeys(item.source_ref for item in citations)),
        limitations=(("部分表格只提供定位；须按 citation_id 读取完整原行组后采用。",)
                     if any(item.requires_context for item in citations) else ())
        + (("部分来源仅提供原文片段，全文任务须按原文件继续读取。",)
           if any(view["omitted_characters"] for view in views if isinstance(view, dict)) else ()),
        data={
            "evidence_views": views,
            "numeric_facts": []
            if generation is None
            else numeric_facts(
                generation,
                {
                    item.citation_id: citation.citation_id
                    for item, citation in zip(selected, citations, strict=True)
                },
                step_ref,
                omit_unselected=len(selected) < len(bundle.evidence),
                citation_windows=citation_windows,
            ),
        },
    )


def conflict_details(groups: tuple[KnowledgeSourceConflictV1, ...]) -> list[JsonValue]:
    """只投影已经完成材料授权的冲突候选，定位不是原文或最终分析。"""
    return [
        {
            "conflict_group_ref": group.conflict_group_ref,
            "candidates": [
                {
                    "source_ref": item.source_ref,
                    "source_version_ref": item.source_version_ref,
                    "material_ref": item.material_ref,
                    "evidence_unit_ref": item.evidence_unit_ref,
                    "source_label": item.source_label,
                    "version_label": item.version_label,
                    "locator": _JSON_VALUE.validate_python(item.locator.to_object()),
                }
                for item in group.candidates
            ],
        }
        for group in groups
    ]


def search_conflict_observation(
    groups: tuple[KnowledgeSourceConflictV1, ...],
    allowed: KnowledgeReauthorizationResultV1,
    scope: KnowledgeScopeV1,
    step_ref: str,
) -> TaskObservation:
    """装包不足仍给出全部已授权候选和精确定位，供当前任务继续选取双方原文。"""
    candidates = {item.evidence_unit_ref: item for group in groups for item in group.candidates}
    materials = {item.evidence_unit_ref: item.material for item in allowed.evidence_bindings}
    if not candidates.keys() <= materials.keys():
        raise ValueError("conflict_candidate_authorization_incomplete")
    citations_list: list[SourceCitation] = []
    for index, item in enumerate(candidates.values(), 1):
        material = materials[item.evidence_unit_ref]
        business_effective_at = material.business_effective_at
        citations_list.append(
            SourceCitation(
                citation_id=f"{step_ref}:{index}",
                source_ref=item.source_ref,
                source_version_ref=item.source_version_ref,
                locator=json.dumps(item.locator.to_object(), ensure_ascii=False),
                source_label=item.source_label,
                space_ref=allowed.space_ref,
                version_label=item.version_label,
                business_effective_at=None if business_effective_at is None else business_effective_at.isoformat(),
                business_timezone=material.business_timezone,
            )
        )
    citations = tuple(citations_list)
    bindings: list[TaskSourceBinding] = []
    originals = tuple(item for item in allowed.evidence_bindings if item.evidence_unit_ref in candidates)
    if len(originals) != len(candidates):
        raise ValueError("conflict_candidate_authorization_incomplete")
    for start in range(0, len(originals), 12):
        targets = tuple(
            KnowledgeHistoricalEvidenceBindingV1(
                KnowledgeHistoricalMaterialBindingV1(
                    item.material.source_ref,
                    item.material.source_version_ref,
                    item.material.material_ref,
                    item.material.acl_policy,
                ),
                index,
                f"CIT-{index:02}",
                item.evidence_unit_ref,
                item.unit_identity_digest,
            )
            for index, item in enumerate(originals[start : start + 12], 1)
        )
        assert allowed.current_access_revision is not None
        group = KnowledgeDependencyGroupV1(
            scope, allowed.space_ref, allowed.knowledge_version_ref, allowed.current_access_revision, targets
        )
        bindings.append(EvidenceSourceBinding.from_group(group))
    return TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text="发现存在版本或口径冲突的已授权来源。本次容量未覆盖完整冲突组原文，可按候选定位继续读取双方。",
        citations=citations,
        source_bindings=tuple(bindings),
        source_refs=tuple(dict.fromkeys(item.source_ref for item in candidates.values())),
        limitations=("此观察仅含冲突来源元数据，未提供候选原文；不能把定位或版本标签当作内容结论。",),
    )


def numeric_facts(
    generation: GroundedGenerationInputV1,
    citation_ids: dict[str, str],
    step_ref: str,
    *,
    character_window: tuple[int, int] | None = None,
    citation_windows: dict[str, tuple[int, int]] | None = None,
    omit_unselected: bool = False,
) -> list[JsonValue]:
    """投影原文已核值与位置；单位和业务期间没有结构真源时明确保持未知。"""
    evidence = {item.citation_id: item for item in generation.evidence_bundle.evidence}
    facts: list[JsonValue] = []
    for item in generation.numeric_fact_candidates:
        if omit_unselected and item.citation_ids[0] not in citation_ids:
            continue
        origin = evidence[item.citation_ids[0]]
        raw = origin.content.encode("utf-8")
        start, end = item.value_byte_range.start_byte, item.value_byte_range.end_byte_exclusive
        character_start, character_end = len(raw[:start].decode("utf-8")), len(raw[:end].decode("utf-8"))
        window = character_window if citation_windows is None else citation_windows.get(origin.citation_id)
        if window is not None and not (window[0] <= character_start < character_end <= window[1]):
            continue
        # 候选旁的原文同样服从实际返回窗口，不能借解释上下文补带未返回的前后文。
        window_start, window_end = window if window is not None else (0, len(origin.content))
        facts.append(
            {
                "fact_ref": f"{step_ref}:{item.fact_id}",
                "value": item.value_decimal,
                "citation_id": citation_ids[origin.citation_id],
                "unit": "",
                "unit_status": "unspecified",
                "value_start_byte": start,
                "value_end_byte": end,
                "source_context": origin.content[
                    max(window_start, character_start - 60) : min(window_end, character_end + 60)
                ],
            }
        )
    return facts


def document_binding(
    authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
    range_inventory: tuple[KnowledgeAnalysisRangeV1, ...] = (),
) -> DocumentSourceBinding:
    """保存冻结的原资料定位，子任务不能以自己的摘要替代原来源。"""
    return DocumentSourceBinding(
        authority_json=authority.canonical_bytes().decode("utf-8"), range_inventory=range_inventory
    )
