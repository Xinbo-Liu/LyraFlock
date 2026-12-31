"""将持久原观察投影为模型输入；引用采用和授权回读以原观察为依据。"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal

from pydantic import JsonValue, TypeAdapter, ValidationError

from agent_contracts.plugins.source_result import MCP_RESULT_CONTRACT, SOURCE_RESULT_CONTRACT
from agent_contracts.runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelMessage,
    ToolCall,
    read_json_object,
)
from agent_contracts.tasks.models import (
    CalculationRecord,
    ObservationView,
    ReadingCoverage,
    SourceCitation,
    TaskObservation,
)
from agent_contracts.tasks.sources import PluginResultSourceBinding
from agent_runtime.context import ModelRequestContext
from app.application.answers.inline_sources import declared_markers
from app.application.tasks.observation_paging import OBSERVATION_PAGE_LIMIT
from app.application.tasks.result_evidence import (
    RESULT_TEXT_READ_LIMIT,
    result_citation_read_arguments,
    result_read_arguments,
)

UPLOAD_SEARCH_PREVIEW_SIZE = 3
SINGLE_SOURCE_PREVIEW_SIZE = 12


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelSource:
    """共享来源版本、标签和业务语境；全部字段相同的描述在单次观察中合并。"""

    source_ref: str
    source_version_ref: str
    source_label: str | None = None
    space_ref: str | None = None
    version_label: str | None = None
    business_effective_at: str | None = None
    business_timezone: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelCitation:
    """以 source_index 关联可读材料摘录或模型解读。显式引用页同时提供原定位和摘要。"""

    citation_id: str
    source_index: int
    answer_marker: str | None = None
    quote: str | None = None
    interpretation: str | None = None
    requires_context: bool = False
    locator: str | None = None
    content_digest: str | None = None
    sheet: str | None = None
    row: int | None = None
    content_kind: Literal["original", "summary"] | None = None
    read_tool: Literal["task.observe"] | None = None
    read_arguments: dict[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelObservation:
    """模型专用表达，不作为持久观察、引用采用或公开 API 的替代合同。"""

    tool_ref: str
    status: Literal["success", "unavailable", "rejected", "needs_input"]
    text: str = ""
    observation_ref: str | None = None
    sources: tuple[ModelSource, ...] = ()
    citations: tuple[ModelCitation, ...] = ()
    source_refs: tuple[str, ...] = ()
    data: dict[str, JsonValue] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    required_disclosures: tuple[str, ...] = ()
    reading_coverage: tuple[ReadingCoverage, ...] = ()
    calculations: tuple[CalculationRecord, ...] = ()
    view: ObservationView | None = None


_MODEL_OBSERVATION = TypeAdapter(ModelObservation)


def _result_reading_data(observation: TaskObservation) -> dict[str, JsonValue]:
    """为模型视图生成外部结果读取参数、分页单位与续读游标。"""
    data = observation.data
    payload = observation.result_payload
    if payload is not None and payload.contract_ref != SOURCE_RESULT_CONTRACT and observation.observation_ref:
        # 普通插件没有逐段原文绑定。只发出已存快照的阅读入口，阅读时重新鉴权并按原合同分页。
        return {**data, "result_reads": [result_read_arguments(observation.observation_ref, [], limit=16)]}
    bindings = tuple(item for item in observation.source_bindings if isinstance(item, PluginResultSourceBinding))
    if len(bindings) != 1:
        return data
    binding = bindings[0]
    paths = data.get("source_paths")
    if payload is not None and payload.contract_ref == SOURCE_RESULT_CONTRACT and isinstance(paths, list):
        data = {key: value for key, value in data.items() if key != "source_paths"}
        data["result_reads"] = [result_read_arguments(binding.step_ref, path) for path in paths[:32]]
    page = data.get("result_page")
    if not isinstance(page, dict) or "value" not in data:
        return data
    end, total, limit = page.get("end_exclusive"), page.get("total"), page.get("limit")
    if type(end) is not int or type(total) is not int or type(limit) is not int:
        raise ValueError("plugin_result_read_cursor_invalid")
    is_text = isinstance(data["value"], str)
    return {**data, "result_page": {**page, "unit": "characters" if is_text else "items", "has_more": end < total,
        "next": result_read_arguments(binding.step_ref, page.get("data_path"), start=end,
            limit=RESULT_TEXT_READ_LIMIT if is_text and binding.plugin_id != "lyra_web" else limit)
            if end < total else None}}


def pending_result_reads(
    messages: tuple[ModelMessage, ...], observations: tuple[TaskObservation, ...],
) -> list[JsonValue]:
    """只把结果分页的成功回执视为已读。普通插件的成功摘要和输入参数不能证明返回值。"""
    unread = {item.observation_ref: item for item in observations
              if item.observation_ref and item.status == "success" and item.result_payload is not None
              and item.result_payload.contract_ref != SOURCE_RESULT_CONTRACT}
    if not unread:
        return []
    for receipt in observations:
        if (receipt.tool_ref != "task.observe" or receipt.status != "success" or not receipt.reread_of
                or not isinstance(page_info := receipt.data.get("result_page"), dict)):
            continue
        original = unread.get(receipt.reread_of)
        if (original and original.result_payload and original.source_bindings
                and receipt.source_bindings == original.source_bindings
                and page_info.get("result_ref") == original.result_payload.result_ref):
            unread.pop(receipt.reread_of, None)
    for message in messages:
        if message.role is not MessageRole.TOOL or message.tool_ref != "task.observe":
            continue
        try:
            page = _MODEL_OBSERVATION.validate_json(message.content_text)
        except ValidationError:
            continue
        if page.status == "success" and page.view is not None and page.view.component == "result":
            unread.pop(page.view.original_observation_ref, None)
    return [result_read_arguments(ref, [], limit=16) for ref in unread]


def _model_data(observation: TaskObservation, include_numeric_facts: bool) -> dict[str, JsonValue]:
    """阅读覆盖替代重复单元描述；可回读且均有原文引用的数值事实按需投影为分页索引。

    include_numeric_facts 为真或观察属于显式回读页时保留数值原记录；缺少原观察引用或引文时也保留原记录。
    """
    data = _result_reading_data(observation)
    if observation.tool_ref == "knowledge.catalog" and isinstance(documents := data.get("documents"), list):
        # 目录只提供可用于选择的来源编号和人可读的版本说明。完整身份保留在原回执。
        data = {**data, "documents": [
            {key: value for key, value in doc.items() if key not in {"source_version_ref", "canonical_document_refs"}}
            if isinstance(doc, dict) else doc for doc in documents
        ]}
    if (observation.tool_ref == "knowledge.search" and observation.view is None and not include_numeric_facts
            and observation.observation_ref and isinstance(data.get("evidence_views"), list)):
        # 已发送的原文或单元格摘录只附确有省略的阅读边界，原观察仍可逐条回读。
        views = data["evidence_views"]
        if isinstance(views, list) and all(isinstance(view, dict) and type(view.get("omitted_characters")) is int
                                           for view in views):
            partial: list[JsonValue] = [view for view in views if isinstance(view, dict) and view["omitted_characters"]]
            data = {key: value for key, value in data.items() if key != "evidence_views"}
            if partial:
                data["evidence_views"] = partial
    if observation.tool_ref == "knowledge.read" and observation.view is None and observation.reading_coverage:
        # reading_coverage 提供范围和续读位置；单元明细由原观察的 data 页回读。
        data = {key: value for key, value in data.items()
                if key not in {"units", "reading_ref", "total_units", "read_characters"}}
    facts = data.get("numeric_facts")
    quoted = {item.citation_id for item in observation.citations if item.quote}
    # 带原文位置的少量数值随引用一起提供，避免把引文编号误作计算操作数。长列表仍按页回读。
    if (isinstance(facts, list) and 0 < len(facts) <= 8
            and all(isinstance(fact, dict) and ("character_start" in fact or "value_start_byte" in fact)
                    and isinstance(fact.get("citation_id"), str) and fact["citation_id"] in quoted for fact in facts)):
        return data
    if (not include_numeric_facts and observation.view is None and observation.observation_ref
            and isinstance(facts, list) and facts
            and "numeric_fact_pages" not in data and "numeric_fact_read" not in data
            and all(isinstance(fact, dict) and isinstance(fact.get("citation_id"), str)
                    and fact["citation_id"] in quoted for fact in facts)):
        pages: list[JsonValue] = []
        start = 0
        while start < len(facts):
            fact = facts[start]
            assert isinstance(fact, dict)
            end = start + 1
            while end < len(facts) and end - start < OBSERVATION_PAGE_LIMIT:
                following = facts[end]
                if not isinstance(following, dict) or following.get("citation_id") != fact["citation_id"]:
                    break
                end += 1
            pages.append({"citation_id": fact["citation_id"], "start": start, "limit": end - start})
            start = end
        data = {key: value for key, value in data.items() if key != "numeric_facts"}
        # 全部区间共用一个可直接调用的入口。路径与原观察绑定，不让模型重建定位或按引文重复传参。
        data["numeric_fact_pages"] = pages
        data["numeric_fact_read"] = {"observation_ref": observation.observation_ref,
                                     "component": "data", "data_path": ["numeric_facts"]}
    return data


def _source(citation: SourceCitation) -> ModelSource:
    return ModelSource(source_ref=citation.source_ref, source_version_ref=citation.source_version_ref,
        source_label=citation.source_label, space_ref=citation.space_ref, version_label=citation.version_label,
        business_effective_at=citation.business_effective_at, business_timezone=citation.business_timezone)


def model_observation(observation: TaskObservation, *, include_numeric_facts: bool = False) -> ModelObservation:
    """按来源语境分组引用，保留原文、限制和阅读游标；数值记录由 include_numeric_facts 控制展开。"""
    sources: dict[ModelSource, int] = {}
    citations: list[ModelCitation] = []
    explicit_citations = observation.view is not None and observation.view.component == "citations"
    for citation in observation.citations:
        source_index = sources.setdefault(_source(citation), len(sources))
        read = result_citation_read_arguments(citation, observation)
        citations.append(ModelCitation(citation_id=citation.citation_id, source_index=source_index,
            quote=citation.quote,
            interpretation=citation.interpretation,
            requires_context=citation.requires_context,
            sheet=citation.sheet, row=citation.row,
            locator=citation.locator if explicit_citations or observation.tool_ref == "attachment.read" else None,
            content_digest=citation.content_digest if explicit_citations else None,
            content_kind=("summary" if citation.requires_context else "original") if read is not None else None,
            read_tool="task.observe" if read is not None and citation.requires_context else None,
            read_arguments=read if citation.requires_context else None))
    data = _model_data(observation, include_numeric_facts)
    refs = tuple(dict.fromkeys(observation.source_refs))
    payload = observation.result_payload
    if payload and payload.contract_ref == MCP_RESULT_CONTRACT and observation.observation_ref:
        # MCP 回读按观察定位。存储身份保留在原快照和授权绑定中，避免模型把它当作读取参数。
        refs = tuple(ref for ref in refs if ref != payload.result_ref)
        if data.get("result_ref") == payload.result_ref:
            data = {key: value for key, value in data.items() if key != "result_ref"}
    return ModelObservation(tool_ref=observation.tool_ref, status=observation.status, text=observation.text,
        observation_ref=observation.observation_ref, sources=tuple(sources), citations=tuple(citations),
        source_refs=refs, data=data, limitations=observation.limitations,
        required_disclosures=observation.required_disclosures, reading_coverage=observation.reading_coverage,
        calculations=observation.calculations, view=observation.view)


def serialize_model_observation(observation: TaskObservation, *, include_numeric_facts: bool = False) -> str:
    """省略模型 DTO 的默认值和空值；data 内的显式 null 游标保持阅读末尾语义。"""
    return _MODEL_OBSERVATION.dump_json(model_observation(observation, include_numeric_facts=include_numeric_facts),
                                       exclude_defaults=True, exclude_none=True).decode()


def _ranked_citations[T: (SourceCitation, ModelCitation)](
    citations: tuple[T, ...], *, leading_hit: bool, preview_size: int = UPLOAD_SEARCH_PREVIEW_SIZE,
) -> tuple[tuple[T, ...], int | None]:
    """保留分项的第一条，或指定预览窗口和其他来源首段，返回原排名的首个折叠位置。"""
    if leading_hit:
        return citations[:1], 1 if len(citations) > 1 else None
    if len(citations) <= preview_size:
        return citations, None
    shown: list[T] = []
    represented: set[int | ModelSource] = set()
    first_hidden = None
    for index, item in enumerate(citations):
        content = not item.requires_context and bool(item.quote or item.interpretation)
        source = item.source_index if isinstance(item, ModelCitation) else _source(item)
        if index < preview_size or content and source not in represented:
            shown.append(item)
            if content:
                represented.add(source)
        elif first_hidden is None:
            first_hidden = index
    return tuple(shown), first_hidden


def _preview_size(call: ToolCall) -> int:
    """同一文档的正文与图片提字可能分到不同片段。标记合同与实际显示共用本次窗口。"""
    args = read_json_object(call.arguments_json)
    sources = args.get("source_refs")
    if isinstance(sources, list) and len(sources) == 1 and args.get("per_source_limit") == SINGLE_SOURCE_PREVIEW_SIZE:
        return SINGLE_SOURCE_PREVIEW_SIZE
    return UPLOAD_SEARCH_PREVIEW_SIZE


@dataclass(frozen=True, slots=True)
class UploadStatementView:
    """首批检索在模型请求中展示的脚注，以及只展示首项的观察。"""

    markers: dict[str, str]
    leading_hits: frozenset[str]


def upload_statement_view(
    calls: tuple[ToolCall, ...], observations: tuple[TaskObservation, ...],
    originals: Mapping[str, tuple[str, str]], aliases: Mapping[str, str], *,
    source_scope: tuple[str, ...] = (), supplemented: bool = False,
) -> UploadStatementView | None:
    """只从已核对版本的原文生成候选。检索省略来源时沿用任务明确限定的文件范围。"""
    versions = set(originals.values())
    source_refs = {source for source, _ in versions}
    if source_scope and set(source_scope) != source_refs:
        return None
    if not aliases or not calls or len(observations) < len(calls):
        return None
    extra = observations[len(calls):]
    if extra and (not supplemented or len(versions) != 1 or len(calls) != 1):
        return None
    leading = len(calls) > 1 and len(source_refs) > 1
    shown: dict[str, str] = {}
    covered: set[tuple[str, str]] = set()
    pages: set[str] = set()
    for call, observation in zip(calls, observations[:len(calls)], strict=True):
        args = read_json_object(call.arguments_json)
        requested = args.get("source_refs", [])
        if (call.tool_ref != "knowledge.search" or not isinstance(query := args.get("query"), str) or not query
                or not isinstance(requested, list) or not all(isinstance(ref, str) for ref in requested)
                or set(requested or source_scope) != source_refs
                or leading and args.get("per_source_limit") != 1
                or observation.tool_ref != call.tool_ref or observation.status != "success"
                or not observation.observation_ref):
            return None
        citations, _ = _ranked_citations(observation.citations, leading_hit=leading, preview_size=_preview_size(call))
        available = {f"[^{aliases[c.citation_id]}]": c.citation_id for c in citations
                     if c.citation_id in aliases and c.quote and not c.requires_context
                     and originals.get(c.citation_id) == (c.source_ref, c.source_version_ref)}
        if not available:
            return None
        shown.update(available)
        covered.update(originals[ref] for ref in available.values())
        pages.add(observation.observation_ref)
    if covered != versions or len(pages) != len(calls):
        return None
    for supplement in extra:
        if (supplement.status != "success" or supplement.tool_ref not in {"knowledge.search", "knowledge.read"}
                or not supplement.observation_ref or supplement.observation_ref in pages):
            return None
        pages.add(supplement.observation_ref)
        for citation in supplement.citations:
            ref = citation.citation_id
            if (citation.quote and not citation.requires_context and ref in aliases
                    and originals.get(ref) == (citation.source_ref, citation.source_version_ref)):
                shown[f"[^{aliases[ref]}]"] = ref
    return UploadStatementView(shown, frozenset(pages) if leading else frozenset())


def initial_search_calls(messages: tuple[ModelMessage, ...], first: int) -> tuple[ToolCall, ...]:
    """从本轮持久消息取出首批检索；后续补读与其他工具保留各自的完整结果。"""
    if first < len(messages) and messages[first].role is MessageRole.ASSISTANT:
        calls = messages[first].tool_calls
        if all(call.tool_ref == "knowledge.search" for call in calls):
            return calls
    return ()


def _mark_citations(view: ModelObservation, markers: Mapping[str, str]) -> ModelObservation:
    """把本次可选的标记加在对应原文上，索引和待补读片段不作为依据。"""
    return replace(view, citations=tuple(
        replace(item, answer_marker=f"[^{markers[item.citation_id]}]")
        if (item.citation_id in markers and not item.requires_context
            and (item.quote or item.interpretation)) else item for item in view.citations
    ))


def _statement_data(view: ModelObservation) -> dict[str, JsonValue]:
    """仅在核对原句时去掉与可引用原文逐字相符的计算索引，保留限制、冲突和读取边界。"""
    facts = view.data.get("numeric_facts")
    if not isinstance(facts, list) or not facts or view.view is not None:
        return view.data
    quotes = {c.citation_id: c.quote.encode() for c in view.citations if c.answer_marker and c.quote}
    for fact in facts:
        if not isinstance(fact, dict):
            return view.data
        ref, value = fact.get("citation_id"), fact.get("value")
        start, end = fact.get("value_start_byte"), fact.get("value_end_byte")
        if (not isinstance(ref, str) or ref not in quotes or not isinstance(value, str)
                or type(start) is not int or type(end) is not int or not 0 <= start < end <= len(quotes[ref])
                or quotes[ref][start:end] != value.encode()):
            return view.data
    return {key: value for key, value in view.data.items() if key != "numeric_facts"}


def source_tool_texts(
    messages: tuple[ModelMessage, ...], first: int, *, answer_markers: dict[str, str] | None = None,
    leading_hits: frozenset[str] = frozenset(), focus_on_marked: bool = False,
    selected_statement: bool = False,
) -> tuple[tuple[int, str], ...]:
    """按首轮相关度向模型展示原片段和可用脚注，补读沿用原观察的顺序与位置。"""
    projections: list[tuple[int, str]] = []
    initial_refs = {call.call_ref: call for call in initial_search_calls(messages, first)}
    for index in range(first, len(messages)):
        message = messages[index]
        if (message.role is not MessageRole.TOOL
                or message.tool_ref not in {"knowledge.search", "knowledge.read", "attachment.read", "task.observe"}):
            continue
        seeded = message.tool_ref == "knowledge.search" and message.tool_call_ref in initial_refs
        if not seeded and not answer_markers:
            continue
        try:
            original = _MODEL_OBSERVATION.validate_json(message.content_text)
        except ValidationError:
            continue
        if original.status != "success":
            continue
        view = original
        if focus_on_marked and answer_markers and message.tool_ref == "knowledge.search":
            focused = tuple(c for c in original.citations if c.citation_id in answer_markers)
            if {c.citation_id for c in focused} != set(answer_markers):
                return ()
            view = replace(original, citations=focused, data={
                "other_candidates": len(original.citations) - len(focused),
                "all_citations": {"observation_ref": original.observation_ref, "component": "citations", "start": 0}})
        elif seeded and original.observation_ref:
            assert message.tool_call_ref is not None
            citations, first_hidden = _ranked_citations(
                original.citations, leading_hit=original.observation_ref in leading_hits,
                preview_size=_preview_size(initial_refs[message.tool_call_ref]))
            if first_hidden is not None:
                view = replace(original, citations=citations, data={**original.data, "remaining_citations": {
                    "count": len(original.citations) - len(citations), "read_with": "task.observe", "arguments": {
                        "observation_ref": original.observation_ref, "component": "citations", "start": first_hidden}}})
        if answer_markers:
            view = _mark_citations(view, answer_markers)
            if selected_statement and message.tool_ref == "knowledge.search":
                view = replace(view, data=_statement_data(view))
        if view != original:
            text = _MODEL_OBSERVATION.dump_json(view, exclude_defaults=True, exclude_none=True).decode()
            projections.append((index, text))
    return tuple(projections)


def declared_source_context(
    observations: tuple[TaskObservation, ...], selected: frozenset[str], *,
    messages: tuple[ModelMessage, ...], first: int, compacted: frozenset[int],
    calculation_refs: frozenset[str] = frozenset(), answer_markers: Mapping[str, str] | None = None,
) -> ModelRequestContext:
    """从已核原观察投影来源与计算；复用同一观察的可见消息或独立送达，不恢复旧调用参数。"""
    if not selected and not calculation_refs:
        return ModelRequestContext()
    markers = answer_markers if answer_markers is not None else declared_markers(observations, selected)
    visible_observations: dict[str, list[tuple[int, ModelObservation]]] = {}
    for index in range(first, len(messages)):
        message = messages[index]
        if index in compacted or message.role is not MessageRole.TOOL:
            continue
        try:
            visible = _MODEL_OBSERVATION.validate_json(message.content_text)
        except ValidationError:
            continue
        if (visible.status != "success" or visible.observation_ref is None
                or visible.tool_ref != message.tool_ref and message.tool_ref != "task.observe"):
            continue
        visible_observations.setdefault(visible.observation_ref, []).append((index, visible))
    projections: dict[int, str] = {}
    supplemental: list[str] = []
    projected_ids: set[str] = set()
    projected_calculations: set[str] = set()
    for original in observations:
        if original.status != "success":
            continue
        citations = tuple(item for item in original.citations
                          if item.citation_id in selected and item.citation_id not in projected_ids
                          and not item.requires_context)
        calculations = tuple(record for record in original.calculations
                             if record.calculation_ref in calculation_refs
                             and record.calculation_ref not in projected_calculations)
        if not citations and not calculations:
            continue
        # 重复读取和引用页沿用原身份；正文与数据始终由已采用观察提供。
        projected_ids.update(item.citation_id for item in citations)
        projected_calculations.update(record.calculation_ref for record in calculations)
        if answer_markers is not None:
            # 同一批文本在本轮和续跑时均由已复核的原观察生成，回读收据不能替代原句。
            readable = model_observation(replace(original, citations=citations))
        else:
            standalone = not calculations and all(item.quote or item.interpretation for item in citations)
            view = replace(original, citations=citations, calculations=calculations,
                           text="" if standalone else original.text,
                           data={} if standalone else original.data,
                           source_refs=() if standalone else original.source_refs)
            readable = model_observation(view, include_numeric_facts=True)
            readable = replace(readable, citations=tuple(
                replace(item, locator=source.locator, content_digest=source.content_digest)
                for item, source in zip(readable.citations, citations, strict=True)))
        readable = _mark_citations(readable, markers)
        body = _MODEL_OBSERVATION.dump_json(readable, exclude_defaults=True, exclude_none=True).decode()
        copies = visible_observations.get(original.observation_ref, ()) if original.observation_ref else ()
        position = copies[0][0] if copies else None
        if position is None:
            supplemental.append(body)
        else:
            projections[position] = body
        for index, visible in copies:
            if index == position:
                continue
            receipt = ModelObservation(tool_ref=visible.tool_ref, status=visible.status,
                observation_ref=visible.observation_ref, text="已选材料见本次答复依据。")
            projections[index] = _MODEL_OBSERVATION.dump_json(
                receipt, exclude_defaults=True, exclude_none=True).decode()
    if answer_markers is not None and projected_ids != selected:
        return ModelRequestContext()
    evidence = (HostToolObservation("answer_evidence", '{"observations":[' + ",".join(supplemental) + "]}")
                .exchange(messages) if supplemental else ())
    return ModelRequestContext(messages=evidence, tool_texts=tuple(sorted(projections.items())))
