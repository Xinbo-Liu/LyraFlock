"""从授权检索证据提取数值和原字节位置；需要回读上下文的表格片段不生成候选。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceBundle, NumericFactCandidateV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1


class SourceNumericExtractorV1:
    """PDF、DOCX 定位正文数值，XLSX 采用已核原件的非公式主格；候选保留原文位置。"""

    def extract(self, bundle: EvidenceBundle, *, native_sources: Mapping[str, tuple[str, str]]
                ) -> tuple[NumericFactCandidateV1, ...]:
        """读取当前来源绑定和完整证据，保留全部原精度，不补单位、期间、实体或数量级。

        每个候选指向一个原文数值区间，完整上下文仍是同一证据；显示出的事实含义需要引用与评阅核对。
        未识别表达式不会被截出部分值。候选与正文共同受原生成输入预算限制。
        """
        result: list[NumericFactCandidateV1] = []
        for evidence in bundle.evidence:
            if evidence.requires_context:
                continue
            source = native_sources.get(evidence.material_ref)
            if source is None:
                continue
            try:
                media_type = ImportMediaTypeV1(source[1])
            except ValueError:
                continue
            if len(evidence.evidence_fact_refs) != 1:
                raise KnowledgeContractError("knowledge_numeric_evidence_ambiguous")
            positions = source_number_positions_v1(
                evidence.content, material_kind=evidence.material_kind,
                native_source_digest=source[0] if media_type is ImportMediaTypeV1.XLSX else None,
                locator=evidence.locator)
            for start, end, value in positions:
                identity = {"evidence_unit_ref": evidence.evidence_unit_ref,
                            "content_digest": evidence.content_digest, "byte_start": start, "byte_end": end}
                result.append(NumericFactCandidateV1(
                    "number." + _digest(identity), value, evidence.evidence_fact_refs[0],
                    ByteRangeV1(start, end), (evidence.citation_id,),
                ))
        return tuple(result)


def _digest(value: Mapping[str, object]) -> str:
    """由证据身份、正文摘要与原字节区间确定数值标识。"""
    return hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()
