"""从已采用的插件结果页生成可复验引用和精确数值；不派发业务查询或猜测单位。"""

from dataclasses import replace
from hashlib import sha256

from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.numeric import text_number_positions
from agent_contracts.foundation.strict_json import (
    canonical_json_bytes,
    dumps_canonical_json,
    loads_strict_json,
    validate_json_path,
)
from agent_contracts.plugins.source_result import (
    MCP_RESULT_CONTRACT,
    SNAPSHOT_RESULT_CONTRACTS,
    mcp_text_sources,
    read_result_sources,
)
from agent_contracts.plugins.web import WEB_PLUGIN_ID
from agent_contracts.tasks.models import SourceCitation, TaskObservation
from agent_contracts.tasks.sources import PluginResultSourceBinding
from app.application.tasks.tool_results import (
    RESULT_PAGE_MAX_BYTES,
    ResultPageTooLarge,
    page_result_value,
    resolve_result_value,
)

_OBSERVATION = TypeAdapter(TaskObservation)
RESULT_TEXT_READ_LIMIT = 4000


def web_body_path(path: object) -> tuple[str, str, int, str] | None:
    """模型读页请求、快照收据和原句定位只接受同一条正文路径，父对象不构成已读证据。"""
    if (isinstance(path, list) and len(path) == 4 and path[:2] == ["data", "pages"]
            and type(path[2]) is int and path[2] >= 0 and path[3] == "text"):
        return "data", "pages", path[2], "text"
    return None


def result_read_arguments(observation_ref: str, path: JsonValue, *, start: int = 0,
                          limit: int = RESULT_TEXT_READ_LIMIT) -> dict[str, JsonValue]:
    """根据原结果绑定与路径生成显式阅读参数；参数本身不授予读取权限。"""
    if not isinstance(path, list):
        raise ValueError("plugin_result_read_path_invalid")
    validate_json_path(path)
    return {"observation_ref": observation_ref, "component": "result", "data_path": list(path),
            "start": start, "limit": limit}


def result_citation_read_arguments(
    citation: SourceCitation, observation: TaskObservation
) -> dict[str, JsonValue] | None:
    """只从该引用的原结果绑定与定位生成回读参数，不用来源名称、UUID 外形或链接猜测。"""
    bindings = tuple(binding for binding in observation.source_bindings
                     if isinstance(binding, PluginResultSourceBinding)
                     and binding.result_ref == citation.source_ref
                     and citation.source_version_ref == "snapshot_" + binding.content_digest)
    if len(bindings) != 1:
        return None
    location = loads_strict_json(citation.locator)
    if (not isinstance(location, dict) or location.get("locator_kind") != "plugin_result"
            or location.get("result_ref") != bindings[0].result_ref):
        raise ValueError("plugin_result_citation_locator_invalid")
    path = location.get("data_path")
    if not isinstance(path, list):
        raise ValueError("plugin_result_citation_locator_invalid")
    return result_read_arguments(bindings[0].step_ref, path)


def result_source_binding(original: TaskObservation) -> PluginResultSourceBinding | None:
    """来源结果须绑定唯一原结果；其他结果合同由通用分页入口读取。"""
    payload = original.result_payload
    if payload is None or payload.contract_ref not in SNAPSHOT_RESULT_CONTRACTS:
        return None
    bindings = tuple(item for item in original.source_bindings if isinstance(item, PluginResultSourceBinding))
    if payload.contract_ref == MCP_RESULT_CONTRACT and not bindings and not original.source_refs:
        # 没有来源绑定的历史回执只能按原来的结果权限读取，不能事后补造引用。
        return None
    if len(bindings) != 1:
        raise ValueError("plugin_result_source_binding_missing")
    binding = bindings[0]
    if (
        binding.result_ref != payload.result_ref
        or binding.contract_ref != payload.contract_ref
        or binding.operation_id != payload.operation_id
        or binding.tool_ref != original.tool_ref
        or binding.step_ref != original.observation_ref
        or binding.content_digest != sha256(canonical_json_bytes(payload.value)).hexdigest()
    ):
        raise ValueError("plugin_result_source_binding_mismatch")
    return binding


def result_evidence_page(
    original: TaskObservation,
    *,
    data_path: tuple[str | int, ...],
    start: int,
    limit: int,
    observation_ref: str | None = None,
    expected_binding: PluginResultSourceBinding | None = None,
) -> TaskObservation | None:
    """页范围内才提取引用和数值，原文字节定位始终相对其完整文本字段。

    复核收据时先比对原结果的完整绑定。读取父对象时只采用页内文本。
    摘要可展示，但须回读原文才能生成计算事实。
    引用和候选连同页面共用容量上限；超出时要求减小页面，不静默省略数值。
    """
    if original.tool_ref == "web.search":
        limit = min(RESULT_TEXT_READ_LIMIT, limit)
        while True:
            try:
                return _read_page(original, data_path, start, limit, observation_ref, expected_binding)
            except ResultPageTooLarge:
                if limit <= 1:
                    raise
                limit //= 2
    return _read_page(original, data_path, start, limit, observation_ref, expected_binding)


def _read_page(
    original: TaskObservation, data_path: tuple[str | int, ...], start: int, limit: int,
    observation_ref: str | None, expected_binding: PluginResultSourceBinding | None,
) -> TaskObservation | None:
    """页内容和范围用同一窗口生成，回查原调用参数也会得到相同的窗口。"""
    binding = result_source_binding(original)
    if expected_binding is not None and binding != expected_binding:
        raise ValueError("插件来源页与原结果身份不一致")
    if binding is None:
        return None
    payload = original.result_payload
    assert payload is not None
    selected, end, total = page_result_value(payload.value, data_path, start, limit)
    citations: list[SourceCitation] = []
    facts: list[JsonValue] = []
    sources = (mcp_text_sources(payload.value) if payload.contract_ref == MCP_RESULT_CONTRACT
               else read_result_sources(payload.value))
    for source in sources:
        if source.path[: len(data_path)] != data_path:
            continue
        remainder = source.path[len(data_path) :]
        if not remainder:
            if not isinstance(selected, str):
                continue
            first, last = start, end
        else:
            # 父数组页的下标仍使用原结果下标；字典页按实际保留的键裁决。
            first_part = remainder[0]
            if isinstance(selected, list):
                if type(first_part) is not int or not start <= first_part < end:
                    continue
            elif isinstance(selected, dict):
                if first_part not in selected:
                    continue
            else:
                continue
            first, last = 0, None
        text = resolve_result_value(payload.value, source.path)
        queried_at = binding.queried_at
        web_fields: dict[str, JsonValue] = {}
        if binding.plugin_id == WEB_PLUGIN_ID:
            # 一次工具调用可能顺序执行多条检索，各页面保留对应请求的实际时间。
            row = resolve_result_value(payload.value, source.path[:-1])
            if not isinstance(row, dict) or row.get("url") != source.source_url:
                raise ValueError("web_page_source_mismatch")
            if isinstance(received := row.get("queried_at"), str):
                queried_at = received
            web_fields = {"plugin_id": WEB_PLUGIN_ID, "truncated": row.get("truncated") is True,
                          "extraction": row.get("extraction")}
        if not isinstance(text, str) or any(stop > len(text) for _, stop, _ in source.segments):
            raise ValueError("plugin_result_source_text_invalid")
        last = len(text) if last is None else last
        previous_end = previous_byte_end = 0
        for segment_start, segment_end, kind in source.segments:
            left, right = max(first, segment_start), min(last, segment_end)
            if right <= left:
                continue
            quote = text[left:right]
            if len(quote) > 16000:
                raise ResultPageTooLarge("result_evidence_page_too_large")
            quote_bytes = quote.encode("utf-8")
            byte_start = previous_byte_end + len(text[previous_end:left].encode("utf-8"))
            byte_end = byte_start + len(quote_bytes)
            previous_end, previous_byte_end = right, byte_end
            identity = dumps_canonical_json([binding.result_ref, source.path, byte_start, byte_end, kind])
            citation_id = "cite_" + sha256(identity.encode()).hexdigest()[:32]
            locator = dumps_canonical_json(
                {
                    "locator_kind": "plugin_result",
                    "result_ref": binding.result_ref,
                    "data_path": source.path,
                    "byte_start": byte_start,
                    "byte_end": byte_end,
                    "content_kind": kind,
                    "queried_at": queried_at,
                    **web_fields,
                    "source_url": source.source_url,
                }
            )
            citation = SourceCitation(
                citation_id=citation_id,
                source_ref=binding.result_ref,
                source_version_ref="snapshot_" + binding.content_digest,
                locator=locator,
                quote=quote,
                content_digest=sha256(quote_bytes).hexdigest(),
                source_label=("查询结果快照：" + source.title)[:120],
                version_label="查询于 " + queried_at,
                requires_context=kind == "summary",
            )
            citations.append(citation)
            if kind == "summary":
                continue
            for relative_start, relative_end, value in text_number_positions(text, start=left, end=right):
                position, stop = byte_start + relative_start, byte_start + relative_end
                facts.append(
                    {
                        "fact_ref": "fact_" + citation_id[5:] + "_" + str(position),
                        "value": value,
                        "unit": "",
                        "unit_status": "unspecified",
                        "citation_id": citation_id,
                        "byte_start": position,
                        "byte_end": stop,
                    }
                )
                if len(facts) > 128:
                    raise ResultPageTooLarge("result_evidence_page_too_large")
    data: dict[str, JsonValue] = {
        "value": selected,
        "numeric_facts": facts,
        "result_page": {
            "version": 1,
            "result_ref": binding.result_ref,
            "data_path": list(data_path),
            "start": start,
            "limit": limit,
            "end_exclusive": end,
            "total": total,
        },
    }
    page = TaskObservation(
        tool_ref="task.observe",
        status=original.status,
        text="外部查询结果快照；数值单位需依据原文确认，查询时间不代表业务期间。",
        citations=tuple(citations),
        data=data,
        source_bindings=(binding,),
        source_refs=(binding.result_ref,),
        observation_ref=observation_ref,
        reread_of=original.observation_ref,
    )
    if len(_OBSERVATION.dump_json(page)) > RESULT_PAGE_MAX_BYTES:
        raise ResultPageTooLarge("result_evidence_page_too_large")
    return page


def result_page_receipt(page: TaskObservation) -> TaskObservation:
    """只持久化有界引用、候选及页参数；业务正文由原结果定位，不再存一份展示值。"""
    return replace(page, data={key: value for key, value in page.data.items() if key != "value"})
