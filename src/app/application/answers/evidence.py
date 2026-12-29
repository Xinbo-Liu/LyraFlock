"""答复核验使用的来源索引、已选正文片段与核查要求。"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256

from pydantic import JsonValue

from agent_contracts.foundation.numeric import source_decimal_v1
from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.plugins.source_result import MCP_RESULT_CONTRACT
from agent_contracts.tasks.models import (
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    CalculationRecord,
    SourceCitation,
    TaskAnswerDeclaration,
    TaskCalculation,
    TaskObservation,
    TaskValidationIssue,
)
from app.application.answers.attachment_coverage import (
    AttachmentCoverages,
    attachment_coverage,
    unavailable_visual_binding,
)
from app.application.answers.citations import observed_source_citations


def unused_source_issue(message: str, field: str = "answer") -> TaskValidationIssue:
    """声明和正文均按同一未采用来源的问题累计纠错。"""
    return TaskValidationIssue(code="citation_required", field=field,
                               source_identity=sha256(b"answer_sources_unused").hexdigest(), message=message)


@dataclass(frozen=True, slots=True)
class ReceiptAnswer:
    """普通工具答复补交采用声明。正文与记录编号由模型选择，数值与单位只能取自同一轮回执。"""

    calculations: Mapping[str, CalculationRecord]
    clock_refs: tuple[str, ...] = ()

    def schema(self) -> str:
        """限制修订响应的对象结构和可选编号，不扩大初始工具权限。"""
        fields: dict[str, object] = {"answer": {"type": "string"}}
        if self.calculations:
            fields["calculation_refs"] = {"type": "array", "items": {"type": "string", "enum": list(self.calculations)},
                                          "maxItems": min(32, len(self.calculations))}
        if self.clock_refs:
            fields["citation_ids"] = {"type": "array", "items": {"type": "string", "enum": list(self.clock_refs)},
                                      "minItems": 1, "maxItems": len(self.clock_refs)}
        return dumps_canonical_json({"type": "object", "properties": fields,
                                     "required": list(fields), "additionalProperties": False})

    def read(self, raw: str) -> tuple[str, TaskAnswerDeclaration] | None:
        """拒绝未知、重复或伪造的计算，再由正常交付流程核对正文与声明。"""
        try:
            data = loads_strict_json(raw)
            keys = {"answer"}
            if self.calculations:
                keys.add("calculation_refs")
            if self.clock_refs:
                keys.add("citation_ids")
            if not isinstance(data, dict) or data.keys() != keys:
                return None
            answer, refs = data["answer"], data.get("calculation_refs", [])
            if (not isinstance(answer, str) or not answer.strip() or len(answer) > PUBLIC_ANSWER_TEXT_MAX_CHARS
                    or not isinstance(refs, list) or len(refs) > 32
                    or any(not isinstance(ref, str) or ref not in self.calculations for ref in refs)
                    or len(refs) != len(set(refs))):
                return None
            selected = tuple(TaskCalculation(calculation_ref=ref, value=self.calculations[ref].value,
                                             unit=self.calculations[ref].unit) for ref in refs)
            cited = data.get("citation_ids", [])
            if (not isinstance(cited, list) or bool(cited) != bool(self.clock_refs)
                    or any(not isinstance(ref, str) or ref not in self.clock_refs for ref in cited)
                    or len(cited) != len(set(cited))):
                return None
            if cited and "[^" not in answer:
                answer = answer.rstrip() + "".join(f"[^{ref}]" for ref in cited)
            return answer, TaskAnswerDeclaration(calculations=selected, citation_ids=tuple(cited))
        except (ValueError, RecursionError):
            return None


@dataclass(frozen=True)
class AnswerEvidence:
    """同一批获准观察建立的来源索引与附件阅读范围。"""

    observations: tuple[TaskObservation, ...]
    citations: Mapping[str, SourceCitation]
    conflicts: set[str]

    @cached_property
    def attachments(self) -> AttachmentCoverages:
        """需要披露或检查阅读范围时才汇总，同次核验共享结果。"""
        return attachment_coverage(self.observations)

    @classmethod
    def read(cls, observations: tuple[TaskObservation, ...]) -> "AnswerEvidence":
        return cls(observations, *observed_source_citations(observations))

    def receipt_answer(self) -> ReceiptAnswer | None:
        """时钟保留实际读数引用；原始材料、附件和需披露限制的观察仍走完整声明。"""
        if not self.observations:
            return None
        records: dict[str, CalculationRecord] = {}
        clocks: list[str] = []
        for item in self.observations:
            if item.citations:
                if item.tool_ref != "calendar.query" or len(item.citations) != 1:
                    return None
                clock, = item.citations
                if (clock.source_ref != "system_clock" or clock.requires_context or not clock.quote
                        or clock.quote != item.data.get("date") or clock.citation_id in self.conflicts):
                    return None
                clocks.append(clock.citation_id)
            if (item.status != "success" or item.source_refs or item.source_bindings
                    or item.required_disclosures or item.limitations or item.reading_coverage
                    or item.tool_ref.startswith(("attachment.", "knowledge.", "agent."))):
                return None
            for record in item.calculations:
                if record.citation_ids or records.setdefault(record.calculation_ref, record) != record:
                    return None
        if not (records or clocks) or len(records) > 32:
            return None
        return ReceiptAnswer(records, tuple(dict.fromkeys(clocks)))

    def scalar_calculation(self, body: str) -> TaskCalculation | None:
        """正文恰好是一次无来源依赖的计算结果时，直接绑定该次回执。"""
        if len(self.observations) != 1:
            return None
        item = self.observations[0]
        if item.tool_ref != "calculator.compute" or item.status != "success" or len(item.calculations) != 1:
            return None
        record, = item.calculations
        scalar = body.strip()
        if (record.citation_ids or item.citations or item.source_bindings or item.required_disclosures
                or item.limitations or item.artifacts or item.result_payload is not None
                or not scalar.endswith(record.unit)):
            return None
        value = source_decimal_v1(scalar.removesuffix(record.unit).strip())
        if value is None or value != source_decimal_v1(record.value):
            return None
        return TaskCalculation(calculation_ref=record.calculation_ref, value=record.value, unit=record.unit)

    def visual_model_unavailable(self, metadata: Mapping[str, JsonValue]) -> bool:
        """仅在本轮全部附件同版核权且只能报告能力缺口时接受状态答复。"""
        selected = metadata.get("attachment_refs")
        if not isinstance(selected, list) or not selected or not all(isinstance(ref, str) for ref in selected):
            return False
        versions: dict[str, str] = {}
        for item in self.observations:
            binding = unavailable_visual_binding(item)
            if (binding is None or binding.conversation_id != metadata.get("conversation_id")
                    or versions.setdefault(binding.attachment_ref, binding.content_digest) != binding.content_digest):
                return False
        return len(versions) == len(selected) and versions.keys() == set(selected)

    def complete_mcp_originals(self) -> dict[str, tuple[str, str]]:
        """仅为本轮一份已完整回读的 MCP 快照开放逐条声明，局部页和多轮操作保留工具选择。"""
        if len(self.observations) != 2 or self.conflicts:
            return {}
        original, page = self.observations
        payload = original.result_payload
        if (payload is None or payload.contract_ref != MCP_RESULT_CONTRACT
                or not original.observation_ref or original.observation_ref != page.reread_of
                or not original.source_bindings or original.source_bindings != page.source_bindings
                or page.tool_ref != "task.observe" or not isinstance(info := page.data.get("result_page"), dict)
                or info.get("result_ref") != payload.result_ref or info.get("data_path") != []
                or info.get("start") != 0 or type(info.get("total")) is not int
                or info.get("end_exclusive") != info["total"]
                or any(item.status != "success" or item.calculations or item.required_disclosures or item.limitations
                       for item in self.observations)
                or original.citations or not 0 < len(page.citations) <= 32
                or any(not c.quote or c.requires_context or c.source_ref != payload.result_ref
                       for c in page.citations)):
            return {}
        return {c.citation_id: (c.source_ref, c.source_version_ref) for c in page.citations}

    def complete_text_originals(self, references: object) -> dict[str, tuple[str, str]]:
        """只为全部读完且有正文依据的同批附件返回可声明的引用。"""
        if (not isinstance(references, list) or len(references) < 2
                or not all(isinstance(ref, str) and ref for ref in references)
                or len(set(references)) != len(references) or self.conflicts
                or any(item.tool_ref != "attachment.read" or item.status != "success"
                       or item.reread_of or item.limitations or item.required_disclosures
                       or len(item.source_bindings) != 1 or not item.citations
                       or any(not c.quote or c.interpretation or c.requires_context for c in item.citations)
                       for item in self.observations)
                or any(not read.complete_text or read.has_images for read in self.attachments.values())):
            return {}
        originals = self.attachment_originals(references)
        if (not originals or len(originals) > 32
                or any(originals.get(c.citation_id) != (c.source_ref, c.source_version_ref)
                       for item in self.observations for c in item.citations)):
            return {}
        return originals

    def attachment_originals(self, references: Sequence[str]) -> dict[str, tuple[str, str]]:
        """单份已读附件的答复可随正文声明。整份摘要另须覆盖所选各原件的唯一版本。"""
        if any(item.calculations or item.artifacts or item.result_payload is not None
               or item.tool_ref != "attachment.read" and requires_answer_declaration((item,))
               for item in self.observations):
            return {}
        versions = set(self.attachments)
        if references:
            if len(versions) != len(references) or {ref for ref, _ in versions} != set(references):
                return {}
        elif len(versions) != 1:
            return {}
        originals = {key: (c.source_ref, c.source_version_ref) for key, c in self.citations.items()
                     if (c.source_ref, c.source_version_ref) in versions and not c.requires_context
                     and key not in self.conflicts and (c.quote or c.interpretation)}
        if set(originals.values()) != versions:
            return {}
        return originals


VISUAL_UNAVAILABLE = "当前没有可用的视觉模型，无法核实图中的内容。请启用支持图片问答的模型后重试。"
VISUAL_INCONCLUSIVE = "本轮未能从图片取得可核实的内容。"
INSUFFICIENT_EVIDENCE = "本轮已读内容不足以核实所问结论。"


def requires_answer_declaration(observations: Iterable[TaskObservation]) -> bool:
    """已采用的来源、资料与计算，以及附件读取的成功或缺口需要声明。

    未取得材料的工具可返回本次失败的说明；已有依据或必需披露仍须随答复核验。
    """
    return any(
        item.tool_ref == "attachment.read" or item.citations or item.calculations
        or item.source_bindings or item.source_refs
        or item.reading_coverage or item.artifacts or item.required_disclosures
        or item.result_payload is not None or (item.status != "unavailable" and item.limitations)
        or (item.status == "success" and item.data and not (
            item.tool_ref in {"agent.read", "agent.wait"}
            and item.data.get("adopted_child_status") in ("blocked", "failed")))
        for item in observations
    )
