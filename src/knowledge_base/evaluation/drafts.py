"""从已授权的原文片段拟定摘录样本；草稿不包含操作者确认、运行结果或代表性证明。"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.table import is_canonical_table_text_v1, iter_table_row_frames_v1
from agent_contracts.knowledge.table_reading import parsed_table_row_reading_v1
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1
from knowledge_base.evaluation.dataset import EvaluationDatasetContextV1, EvaluationSourcePreparationV1
from knowledge_base.evaluation.dataset_assets import (
    PreparedEvaluationDatasetV1,
    prepare_evaluation_dataset_definition_v1,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceObservationV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, EVALUATION_COHORT_MEMBERS_V1


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationDraftEvidenceV1:
    """拟稿只消费实际分段和原定位；不能将预览截断文本或模型输出冒充原文。"""

    observation: EvaluationEvidenceObservationV1
    content: str
    content_shape: Literal["prose", "table"]
    source_label: str | None = None

    def __post_init__(self) -> None:
        if (
            not self.content.strip()
            or self.content_shape not in {"prose", "table"}
            or self.source_label is not None
            and (not isinstance(self.source_label, str) or not self.source_label.strip())
            or "sha256:" + sha256(self.content.encode("utf-8")).hexdigest() != self.observation.content_identity_digest
        ):
            raise KnowledgeContractError("evaluation_draft_evidence_invalid")


def _encode_with_digest(value: Mapping[str, object], field: str) -> tuple[bytes, str]:
    """返回带摘要的规范对象和清单引用同一对象所用的摘要。"""
    digest = "sha256:" + sha256(canonical_json_bytes_v1(value)).hexdigest()
    return canonical_json_bytes_v1({**value, field: digest}), digest


def draft_evaluation_dataset_v1(
    *,
    dataset_ref: str,
    evidence: tuple[EvaluationDraftEvidenceV1, ...],
    context: EvaluationDatasetContextV1,
    preparations: tuple[EvaluationSourcePreparationV1, ...],
    identity_source: Literal["workbench"],
    user_account_ref: str,
    organization_context_ref: str,
    created_at: datetime,
    new_ref: Callable[[], str],
    data_basis: Literal["real", "synthetic"],
    user_access_scenario_ref: str | None = None,
) -> PreparedEvaluationDatasetV1:
    """生成可编辑的摘录问题和原文标准，保存时仍处于待确认状态。

    使用上游读取的完整取样，来源与材料由独立目录核验。拟稿不推断数值单位、业务口径、
    文件家族近重复关系或业务代表性；相应缺口在确认与交付评测中保持可见。
    """
    if (
        not evidence
        or created_at.tzinfo is None
        or context.dataset_role not in {"internal_development", "version_evaluation"}
        or context.counterpart_dataset_bindings
    ):
        raise KnowledgeContractError("evaluation_draft_input_invalid")
    source_by_material = {ref: source for source in context.source_objects for ref in source.material_refs}
    samples: dict[str, bytes] = {}
    atoms: dict[str, bytes] = {}
    sample_inventory: list[dict[str, object]] = []
    atom_inventory: list[dict[str, object]] = []
    assignments: list[dict[str, object]] = []
    cohorts: dict[str, dict[str, list[str]]] = {
        dimension: {member: [] for member in members} for dimension, members in EVALUATION_COHORT_MEMBERS_V1.items()
    }
    scenario_ref = user_access_scenario_ref or new_ref()
    seen: set[bytes] = set()
    for item in evidence:
        observed = item.observation
        source = source_by_material.get(observed.material_ref)
        if (
            source is None
            or observed.space_ref != context.space_ref
            or (source.source_ref, source.source_version_ref) != (observed.source_ref, observed.source_version_ref)
        ):
            raise KnowledgeContractError("evaluation_draft_source_mismatch")
        content_identity = canonical_json_bytes_v1(observed.content_identity_object())
        if content_identity in seen:
            continue
        seen.add(content_identity)
        sample_ref, atom_ref = new_ref(), new_ref()
        atom = {"evidence_atom_ref": atom_ref, **observed.to_object()}
        atoms[atom_ref], atom_digest = _encode_with_digest(atom, "evidence_atom_digest")
        atom_inventory.append({"evidence_atom_ref": atom_ref, "evidence_atom_digest": atom_digest})
        positions = tuple(source_number_positions_v1(
            item.content, material_kind=item.content_shape,
            native_source_digest=source.source_object_digest if source.file_format == "xlsx" else None,
            locator=item.observation.locator))
        # 这里只准备原值，不将未识别的业务含义判定为原文没有。草稿仍需操作者逐项核对后确认。
        numbers = [{"entity_ref": None, "metric_ref": None, "value_decimal": value, "unit_ref": None,
                    "scale": "1", "currency": None, "period_or_as_of": None, "qualifier": None,
                    "tolerance_policy": "exact", "evidence_atom_refs": [atom_ref]}
                   for _start, _end, value in positions]
        values = {
            "audience_kind": context.audience_kind,
            "authorization_state": "authorized",
            "query_route": "hybrid",
            "file_format": source.file_format,
            "content_shape": item.content_shape,
            "result_status": "sufficient",
            "numeric_type": "numeric" if numbers else "non_numeric",
            "source_state": "current",
            "query_complexity": "single_fact",
        }
        question, content = _draft_excerpt(item, positions)
        sample = {
            "sample_ref": sample_ref,
            "query_text": question,
            "user_replies": [],
            "scope_binding": {
                "space_ref": context.space_ref,
                "audience_kind": context.audience_kind,
                "use_context": context.use_context,
                "user_access_scenario_ref": scenario_ref,
                "authorization_expectation": "allow",
                "selected_source_refs": [source.source_ref],
                "space_expectation": {"allowed_space_refs": [context.space_ref], "rejected_space_refs": []},
            },
            "expected_route": "hybrid",
            "expected_time_intent": "current",
            "expected_retrieval_status": "sufficient",
            "expected_retrieval_reason_code": "acceptable_evidence_bundle",
            "expected_answer_status": "sufficient",
            "expected_answer_reason_code": "acceptable_evidence_bundle",
            "acceptable_evidence_bundles": [
                {
                    "bundle_ref": new_ref(),
                    "required_groups": [
                        {"group_ref": new_ref(), "acceptable_atom_refs": [atom_ref], "minimum_match_count": 1}
                    ],
                    "required_evidence_atom_refs": [],
                    "optional_evidence_atom_refs": [],
                    "prohibited_evidence_atom_refs": [],
                }
            ],
            "claims": [
                {
                    "claim_ref": new_ref(),
                    "normalized_claim": content,
                    "required_evidence_atom_refs": [atom_ref],
                    "prohibited_evidence_atom_refs": [],
                    "numeric_tuple_ordinals": list(range(1, len(numbers) + 1)),
                }
            ],
            "conflict_groups": [],
            "numeric_tuples": numbers,
            "refusal_basis": None,
            "gold_generation_fixture": {"evidence_atom_refs": [atom_ref]},
            "axis_codes": sorted(EVALUATION_AXES_V1),
            "cohort_codes": sorted(f"{key}:{value}" for key, value in values.items()),
            "relevance_grades": {atom_ref: 3},
        }
        samples[sample_ref], sample_digest = _encode_with_digest(sample, "sample_digest")
        sample_inventory.append({"sample_ref": sample_ref, "sample_digest": sample_digest})
        assignments.append(
            {
                "sample_ref": sample_ref,
                "dataset_role": context.dataset_role,
                "source_object_refs": [source.source_object_ref],
                "source_family_refs": [source.source_family_ref],
                "group_refs": None,
            }
        )
        for dimension, value in values.items():
            cohorts[dimension][value].append(sample_ref)
    for members in cohorts.values():
        for refs in members.values():
            refs.sort()
    manifest = {
        "schema_version": "kb.evaluation-dataset-manifest/2",
        "dataset_ref": dataset_ref,
        "dataset_role": context.dataset_role,
        "space_ref": context.space_ref,
        "audience_kind": context.audience_kind,
        "data_basis": data_basis,
        "governance_record_refs": list(context.governance_record_refs),
        "source_dependencies_digest": context.source_dependencies_digest,
        "user_access_scenarios": [
            {
                "user_access_scenario_ref": scenario_ref,
                "expected_identity_source": identity_source,
                "expected_principal_ref": user_account_ref,
                "org_context_ref": organization_context_ref,
            }
        ],
        "samples": sorted(sample_inventory, key=lambda row: str(row["sample_ref"])),
        "evidence_atoms": sorted(atom_inventory, key=lambda row: str(row["evidence_atom_ref"])),
        "cohort_inventory": cohorts,
        "split_and_near_duplicate_result": {
            "rules": None,
            "assignments": sorted(assignments, key=lambda row: str(row["sample_ref"])),
        },
        "created_at": created_at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
    }
    manifest_bytes, _ = _encode_with_digest(manifest, "dataset_identity_digest")
    return prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=manifest_bytes,
        sample_objects=samples,
        evidence_atom_objects=atoms,
        qualification_canonical_bytes=None,
        source_preparations=preparations,
        counterpart_manifests=(),
        counterpart_dataset_bindings=(),
        expected_context=context,
    )


def _draft_excerpt(item: EvaluationDraftEvidenceV1, positions: tuple[tuple[int, int, str], ...]) -> tuple[str, str]:
    """由同一原文生成问题和标准摘录。原生表格题引用一个完整行组，正文数值留待填写。"""
    label = "资料" if item.source_label is None else f"《{item.source_label}》"
    if item.content_shape == "table" and is_canonical_table_text_v1(item.content):
        rows = [row for _start, _end, row in iter_table_row_frames_v1(item.content)]
        if len(rows) != 1:
            raise KnowledgeContractError("evaluation_draft_evidence_invalid")
        row = rows[0]
        reading = parsed_table_row_reading_v1(row)
        cells = row["cells"]
        assert isinstance(cells, list)
        names = list(dict.fromkeys(str(cell[1]) for cell in cells if cell[2] is None and not cell[4] and cell[1]))
        subject = reading.subject + ("，行内文字“" + " / ".join(names) + "”" if names else "")
        return f"请根据{label}的“{subject}”，说明这一行记录的数据及原表实际给出的限定条件。", reading.text
    if positions:
        raw, offset = item.content.encode("utf-8"), 0
        parts: list[str] = []
        for start, end, _value in positions:
            parts.extend((raw[offset:start].decode("utf-8"), "〔待核对数值〕"))
            offset = end
        parts.append(raw[offset:].decode("utf-8"))
        context = re.sub(r"\s+", " ", "".join(parts)).strip()
        return f"请根据{label}补全这段摘录中缺少的数值，并说明原文给出的限定条件：“{context}”", item.content
    locator = item.observation.locator.to_object()
    position = f"第 {locator['node_ordinal']} 个内容片段"
    return f"{label}在{position}说明了哪些事实或条件？请仅按原文回答。", item.content
