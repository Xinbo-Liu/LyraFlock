"""原任务观察的显式分页与回读回执；不改变原日志、来源、数值或执行状态。"""

from dataclasses import replace
from itertools import islice
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from agent_contracts.tasks.models import ObservationView, TaskObservation
from agent_contracts.tasks.sources import PluginResultSourceBinding
from app.application.tasks.tool_results import page_result_value, resolve_result_value
from app.schemas.common import JsonValuePath

type ObservationComponent = Literal["text", "citations", "data", "result", "reading_coverage", "calculations"]
OBSERVATION_PAGE_LIMIT = 16000


class ReadObservationArguments(BaseModel):
    """以原观察引用、组件和游标定位本任务已采用的事实；参数不授予权限或派发业务取数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    observation_ref: str = Field(min_length=1, max_length=256)
    component: Literal[
        "complete", "text", "citations", "data", "result", "reading_coverage", "calculations"
    ] = "complete"
    data_path: JsonValuePath = Field(default_factory=list,
        description="组件内的一条路径。逐层填写对象键或从零起的数组下标。连续多项用 start 和 limit。")
    start: int = Field(default=0, ge=0)
    limit: int = Field(default=128, ge=1, le=OBSERVATION_PAGE_LIMIT,
        description="字符串按字符、容器按项目计数；文本阅读建议显式传4000，续读采用返回的next。"
                    "默认128仅是本页长度，不表示全文。结果过大时收窄路径或页面。")


class InvalidObservationPage(ValueError):
    """请求未指向原观察中的可读取组成部分，不能将参数错误当未知外呼。"""


def reread_receipt(observation: TaskObservation, *, observation_ref: str | None = None) -> TaskObservation:
    """构造 task.observe 的原引用收据；原证据与授权绑定从被引用步骤取得。"""
    if observation.observation_ref is None:
        raise InvalidObservationPage("observation_reference_missing")
    return TaskObservation(tool_ref="task.observe", status=observation.status, text="",
        observation_ref=observation_ref, reread_of=observation.observation_ref,
        source_bindings=tuple(item for item in observation.source_bindings
            if observation.reread_of is not None and isinstance(item, PluginResultSourceBinding)),
        source_refs=tuple(dict.fromkeys((*observation.source_refs,
                                        *(item.source_ref for item in observation.citations)))))


def _references(value: object) -> set[str]:
    """只收集完整字符串身份供来源元数据关联，不识别正文关键词或推断引用。"""
    if isinstance(value, str):
        return {value}
    references: set[str] = set()
    if isinstance(value, tuple | list):
        for item in value:
            references.update(_references(item))
    elif isinstance(value, dict):
        for item in value.values():
            references.update(_references(item))
    return references


def page_observation(observation: TaskObservation, *, original_ref: str, component: ObservationComponent,
                     data_path: tuple[str | int, ...], start: int, limit: int) -> TaskObservation:
    """按显式范围构造原观察页；数值记录整体保留，正文分段有原引用及准确游标。"""
    citation_index: int | None = None
    citation_field = ""
    value: JsonValue = None
    selected_result: JsonValue = None
    citation_text = ""
    if component == "result":
        if observation.result_payload is None:
            raise InvalidObservationPage("observation_result_unavailable")
        try:
            selected_result, end, total = page_result_value(observation.result_payload.value, data_path, start, limit)
        except ValueError as error:
            raise InvalidObservationPage(str(error)) from error
    elif component == "data":
        try:
            value = resolve_result_value(observation.data, data_path)
        except ValueError as error:
            raise InvalidObservationPage("observation_data_path_invalid") from error
        total = len(value) if isinstance(value, str | list | tuple | dict) else 1
    elif component == "citations" and data_path:
        if (len(data_path) != 2 or type(data_path[0]) is not int or data_path[1] not in {"quote", "interpretation"}
                or not 0 <= data_path[0] < len(observation.citations)):
            raise InvalidObservationPage("observation_citation_path_invalid")
        citation_index = data_path[0]
        citation_field = str(data_path[1])
        citation = observation.citations[citation_index]
        content = citation.quote if citation_field == "quote" else citation.interpretation
        if content is None:
            raise InvalidObservationPage(f"observation_citation_{citation_field}_unavailable")
        citation_text = content
        total = len(citation_text)
    elif component == "citations":
        total = len(observation.citations)
    elif component == "text":
        total = len(observation.text)
    elif component == "reading_coverage":
        total = len(observation.reading_coverage)
    else:
        total = len(observation.calculations)
    if component not in {"data", "result", "citations"} and data_path:
        raise InvalidObservationPage("observation_data_path_not_applicable")
    if component != "result":
        if start < 0 or start > total or limit < 1:
            raise InvalidObservationPage("observation_page_cursor_invalid")
        end = min(total, start + limit)
    view = ObservationView(original_observation_ref=original_ref, component=component, data_path=data_path,
                           start=start, end_exclusive=end, total=total)
    # 回读页不是新的原来源；真实采用仍从完整日志恢复原引文。模型表达由独立序列化边界负责。
    projected = replace(
        observation, text="", data={}, calculations=(), reading_coverage=(), citations=(), view=view,
        source_bindings=(), artifacts=(), reread_of=None, result_payload=None,
        source_refs=tuple(dict.fromkeys(observation.source_refs)),
    )
    if component in {"data", "result"}:
        selected: JsonValue
        if component == "result":
            selected = selected_result
        elif isinstance(value, str | list):
            selected = value[start:end]
        elif isinstance(value, dict):
            selected = dict(islice(value.items(), start, end))
        else:
            if start:
                raise InvalidObservationPage("observation_scalar_cursor_invalid")
            selected = value
        key = data_path[0] if len(data_path) == 1 and isinstance(data_path[0], str) else "value"
        references = _references(selected)
        return replace(projected, data={key: selected}, citations=tuple(replace(item, quote=None, interpretation=None)
            for item in observation.citations if item.citation_id in references))
    if component == "text":
        return replace(projected, text=observation.text[start:end],
            citations=tuple(replace(item, quote=None, interpretation=None) for item in observation.citations))
    if citation_index is not None:
        return replace(projected, citations=(replace(observation.citations[citation_index],
            quote=citation_text[start:end] if citation_field == "quote" else None,
            interpretation=citation_text[start:end] if citation_field == "interpretation" else None),))
    if component == "citations":
        return replace(projected, citations=observation.citations[start:end])
    if component == "reading_coverage":
        return replace(projected, reading_coverage=observation.reading_coverage[start:end])
    return replace(projected, calculations=observation.calculations[start:end])
