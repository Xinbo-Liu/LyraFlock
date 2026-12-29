"""视觉 OCR 使用真实受控传输与容量许可，只有推理响应为合成数据。"""

import asyncio
import base64
import json
from ipaddress import IPv4Address
from time import monotonic
from typing import get_args

import httpx2
import pytest

from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName
from agent_contracts.plugins.models import PluginBinaryResource, PluginCallContext
from agent_contracts.plugins.ocr_capabilities import (
    OcrAdapter,
    RecognitionCapabilities,
    recognition_declaration,
    resolve_recognition,
)
from agent_contracts.runtime.model_configuration import model_resource_ref
from internal_plugins.ocr.configuration import (
    STANDARD_VISION_PREPROCESSING_REVISION,
    OcrModelDeployment,
)
from internal_plugins.ocr.engine import OcrEngineError
from internal_plugins.ocr.models import OcrExecutionSelection, VisionOcrParameters
from internal_plugins.ocr.vision import VisionOcrEngine, _VisualAnswer
from model_gateway.admission import ModelResourceAdmission
from safe_upstream import SafeUpstreamError, SafeUpstreamJsonClient
from tests.ocr_test_support import png


@pytest.mark.anyio
@pytest.mark.parametrize("structured_output", [False, True])
@pytest.mark.parametrize("outcome", [
    "question", "off", "on", "standard", "thinking", "invalid", "fenced", "table_data", "table_span", "empty_content",
    "budget", "budget_without_usage", "model", "bad_choices", "unexpected_finish", "http_error", "timeout", "cancel",
])
async def test_independent_vision_request_and_release(outcome: str, structured_output: bool) -> None:
    """图像、参数、模型身份及结构均真实核对；取消后原容量许可可以再次取得。"""
    generic = outcome in {"standard", "thinking"}
    model = OcrModelDeployment(
        model_ref="vision",
        title="视觉模型",
        adapter="vision_chat",
        model_id="neutral-vision",
        capabilities=RecognitionCapabilities(
            text=True, table=not generic, visual_question=outcome == "question",
            template_profile="thinking" if outcome == "thinking" else "standard" if generic else "qwen",
            structured_output=structured_output,
        ),
        model_revision="model-revision",
        runtime_revision="b" * 64,
        preprocessing_revision=STANDARD_VISION_PREPROCESSING_REVISION,
        endpoint="http://vision.invalid/v1/chat/completions",
        allowed_hosts=("vision.invalid",),
        allowed_ip_cidrs=("10.20.0.0/16",),
        resource_identity="shared-physical-model",
    )
    raw = json.dumps({"blocks": [{"kind": "text", "text": "(001,234.00) 0.50%", "bbox": None, "table": None}]})
    if outcome == "table_data":
        raw = json.dumps({"blocks": [{"kind": "table", "text": "设备编号 数量", "bbox": None,
            "table": {"rows": 2, "columns": 2, "cells": [
                {"row": r, "column": c, "text": value, "rowspan": 1, "colspan": 1, "header": r == 0}
                for r, row in enumerate((("设备编号", "数量"), ("ZX-417", "0036.00"))) for c, value in enumerate(row)
            ]}}]})
    if outcome == "question":
        raw = json.dumps({"findings": [{"subject": "标记", "basis": "外观", "value": "圆形",
                                        "bbox": [40, 100, 300, 360]}],
                          "positions": [{"subject": "标记", "reference": None, "axis": "horizontal"}]})
    entered = asyncio.Event()
    never = asyncio.Event()
    events: list[DiagnosticEvent] = []

    def record(event: DiagnosticEvent) -> None:
        events.append(event)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        assert payload["max_tokens"] == 1024 and payload["temperature"] == 0.2
        if outcome == "standard":
            assert "chat_template_kwargs" not in payload
        elif outcome == "thinking":
            assert payload["chat_template_kwargs"] == {"enable_thinking": True}
        else:
            assert payload["chat_template_kwargs"] == {
                "enable_thinking": outcome in {"on", "budget", "budget_without_usage"}, "preserve_thinking": False,
            }
        if structured_output:
            assert payload["response_format"]["type"] == "json_schema"
            schema = payload["response_format"]["json_schema"]
            field = "findings" if outcome == "question" else "blocks"
            expected = [field, "positions"] if outcome == "question" else [field]
            assert schema["strict"] is True and schema["schema"]["required"] == expected
        else:
            assert "response_format" not in payload
            field = "findings" if outcome == "question" else "blocks"
            assert f'"{field}"' in payload["messages"][0]["content"]
        assert "tools" not in payload
        url = payload["messages"][1]["content"][1]["image_url"]["url"]
        assert base64.b64decode(url.split(",", 1)[1]) == png()
        entered.set()
        if outcome == "cancel":
            await never.wait()
        if outcome == "timeout":
            raise httpx2.ReadTimeout("fixture upstream timed out")
        if outcome == "http_error":
            return httpx2.Response(503, json={"body": "private-response-marker"})
        content = {
            "invalid": "{}", "fenced": f"```json\n{raw}\n```", "empty_content": None,
            "table_span": json.dumps({"blocks": [{"kind": "table", "text": "private-response-marker", "bbox": None,
                "table": {"rows": 1, "columns": 1, "cells": [{"row": 0, "column": 0, "text": "value",
                                                          "rowspan": 2, "colspan": 1, "header": False}]}}]}),
        }.get(outcome, raw)
        finish = {"budget": "length", "budget_without_usage": "length", "unexpected_finish": "abort"}.get(
            outcome, "stop",
        )
        response: dict[str, object] = {
            "model": "changed" if outcome == "model" else model.model_id,
            "choices": [] if outcome == "bad_choices" else [
                {"finish_reason": finish, "message": {"content": content}},
            ],
        }
        if outcome == "budget":
            response["usage"] = {"completion_tokens": 1024, "completion_tokens_details": {"reasoning_tokens": 1012}}
        return httpx2.Response(200, json=response)

    async def resolver(_host: str, _port: int) -> tuple[IPv4Address, ...]:
        return (IPv4Address("10.20.0.8"),)

    selection = OcrExecutionSelection(
        configuration_revision=3,
        model=model.identity(),
        mode="on" if outcome in {"on", "thinking", "budget", "budget_without_usage"} else "off",
        parameters=VisionOcrParameters(max_output_tokens=1024, temperature=0.2),
        visual_question="左侧是什么形状？" if outcome == "question" else None,
    )
    client = SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler),
                                    diagnostic_emitter=record)
    admission = ModelResourceAdmission()
    await client.astart()
    try:
        engine = VisionOcrEngine(client, model, None, admission, record)
        task = asyncio.create_task(
            engine.recognize(
                PluginBinaryResource("image", "image/png", png()),
                PluginCallContext("image", "trace", monotonic() + 5),
                selection,
            )
        )
        if outcome == "cancel":
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome in {"timeout", "http_error"}:
            with pytest.raises(SafeUpstreamError):
                await task
        elif outcome == "table_data":
            result = await task
            assert result.blocks[0].text == "设备编号\t数量\nZX-417\t0036.00"
            assert result.raw_output == raw
        elif outcome == "question":
            result = await task
            assert not result.blocks and result.attributes[0].text == "外观　标记：圆形" and result.raw_output == raw
            assert result.positions[0].direction == "左侧"
        elif outcome in {"off", "on", "standard", "thinking"}:
            result = await task
            assert result.blocks[0].text == "(001,234.00) 0.50%" and result.raw_output == raw
        else:
            budget_limited = outcome in {"budget", "budget_without_usage"}
            with pytest.raises(OcrEngineError, match="budget" if budget_limited else "result_invalid"):
                await task
            transport, = (event for event in events if event.event_name == DiagnosticEventName.UPSTREAM_HTTP_RESPONSE)
            assert transport.status == "success"
            decision = events[-1]
            assert decision.event_name == DiagnosticEventName.OCR_PHASE and decision.status == "failed"
            assert decision.trace_id == transport.trace_id == "trace"
            assert isinstance(decision.context, dict)
            expected = {
                "model": ("response", "model_mismatch", None),
                "bad_choices": ("response", "choices_invalid", None),
                "unexpected_finish": ("response", "finish_reason_invalid", None),
                "empty_content": ("response", "content_missing", None),
                "fenced": ("validation", "json_invalid", None),
                "invalid": ("validation", "schema_invalid", "/blocks"),
                "table_span": ("validation", "ocr_table_structure_invalid", "/blocks/0/table"),
            }
            if budget_limited:
                assert decision.context["reason"] == "ocr_output_budget_exceeded"
                assert decision.context["finish_reason"] == "length" and decision.context["max_output_tokens"] == 1024
                assert decision.context.get("output_tokens") == (1024 if outcome == "budget" else None)
                assert decision.context.get("reasoning_tokens") == (1012 if outcome == "budget" else None)
            else:
                assert (decision.context["phase"], decision.context["reason"], decision.context.get("field_path")
                        ) == expected[outcome]
        if outcome in {"timeout", "http_error"}:
            transport, = (event for event in events if event.event_name == DiagnosticEventName.UPSTREAM_HTTP_RESPONSE)
            assert transport.status == "failed" and isinstance(transport.context, dict)
            assert transport.context["failure_stage"] == ("deadline" if outcome == "timeout" else "response")
        assert "private-response-marker" not in repr([event.context for event in events])
        async with admission.acquire(model_resource_ref(model.endpoint, model.resource_identity), remaining=lambda: 1):
            pass
    finally:
        await admission.aclose()
        await client.aclose()


def test_physical_model_identity_ignores_adapter_and_network_alias() -> None:
    """容器及宿主地址不同，只要部署身份相同就必须竞争同一组容量槽位。"""
    assert model_resource_ref("http://127.0.0.1:9001/v1/chat/completions", "qwen-generation") == (
        model_resource_ref("http://host.internal:9001/v1/chat/completions", "qwen-generation")
    )
    assert model_resource_ref("http://localhost:9001/v1/chat/completions", "qwen-generation") != (
        model_resource_ref("http://localhost:9001/v1/chat/completions", "another-physical-model")
    )


def test_recognition_capabilities_are_explicit_and_restricted() -> None:
    """拒绝身份猜测、伪布尔、未知字段，以及专用协议扩大授权。"""
    with pytest.raises(ValueError, match="required"):
        resolve_recognition("vision_chat", None)
    with pytest.raises(ValueError, match="unsupported"):
        resolve_recognition("unregistered", None)
    with pytest.raises(ValueError, match="mismatch"):
        resolve_recognition("unlimited", RecognitionCapabilities(True, True, True))
    for invalid in ({"text": "true"}, {"other": False}, {"text": 1}, {"structured_output": 1},
                    {"structured_output": "false"}, {"template_profile": "unknown"}):
        with pytest.raises(ValueError, match="invalid"):
            recognition_declaration({"text": True, "table": False, "visual_question": False, **invalid})
    with pytest.raises(ValueError, match="empty"):
        RecognitionCapabilities(False, False, False)


def test_text_only_model_rejects_visual_questions_tables_and_thinking() -> None:
    """模型名不得放大显式能力，快照重载不得丢失限制。"""
    service = OcrModelDeployment(
        model_ref="vision", title="只提取文字", adapter="vision_chat", model_id="Qwen-VL",
        model_revision="model-revision", runtime_revision="c" * 64,
        preprocessing_revision=STANDARD_VISION_PREPROCESSING_REVISION,
        endpoint="http://vision.invalid/v1/chat/completions", allowed_hosts=("vision.invalid",),
        allowed_ip_cidrs=("10.20.0.0/16",), resource_identity="shared-physical-model",
        capabilities=RecognitionCapabilities(True, False, False),
    )
    selection = OcrExecutionSelection(
        configuration_revision=1, model=service.identity(), mode="off",
        parameters=VisionOcrParameters(adapter="vision_chat"),
    )
    data = selection.model_dump(mode="json")
    assert OcrExecutionSelection.model_validate(data) == selection
    for override in ({"recognition": "table"}, {"visual_question": "左边是什么图形？"}, {"mode": "on"}):
        with pytest.raises(ValueError, match="能力|视觉问题"):
            OcrExecutionSelection.model_validate({**data, **override})
    data["model"].pop("capabilities")
    with pytest.raises(ValueError, match="required"):
        OcrExecutionSelection.model_validate(data)


def test_visual_protocol_has_no_implicit_template_or_schema() -> None:
    """新部署只选择传输协议。视觉模板和结构化输出分别由实际能力决定。"""
    assert set(get_args(OcrAdapter)) == {"unlimited", "vision_chat"}
    assert VisionOcrParameters().adapter == "vision_chat"
    for profile in ("standard", "thinking", "qwen"):
        features = recognition_declaration({
            "text": False, "table": True, "visual_question": False, "template_profile": profile,
        })
        capabilities = resolve_recognition("vision_chat", features)
        assert not capabilities.structured_output and not capabilities.text and capabilities.table
        assert not capabilities.supports("auto", question=True)
    with pytest.raises(ValueError, match="mismatch"):
        resolve_recognition("unlimited", RecognitionCapabilities(True, True, False, structured_output=True))


@pytest.mark.parametrize(("reference", "direction"), [
    ((440, 20, 620, 230), "左侧"), ((0, 20, 70, 90), "右侧"), ((190, 20, 430, 100), ""),
    ((230, 250, 430, 360), ""), ((0, 20, 1001, 60), ""), (None, ""),
])
def test_only_separable_objects_produce_a_relative_relation(
    reference: tuple[int, int, int, int] | None, direction: str,
) -> None:
    """在所问轴交叠或相接均不能以另一轴的差异代替。识别失败仍保留可核对的属性。"""
    inputs: dict[str, object] = {
        "findings": [{"basis": "外观", "subject": "P-08/A", "value": "圆形", "bbox": [100, 30, 230, 60]},
                     {"basis": "定位", "subject": "区域[乙]", "value": "", "bbox": reference}],
        "positions": [{"subject": "P-08/A", "reference": "区域[乙]", "axis": "horizontal"}],
    }
    blocks, positions, warnings = _VisualAnswer.model_validate_json(json.dumps(inputs), strict=True).evidence()
    assert len(blocks) == 1 and "圆形" in blocks[0].text
    if direction:
        assert len(positions) == 1 and positions[0].direction == direction and not warnings
    else:
        assert not positions and warnings == ("visual_position_unavailable",)


@pytest.mark.parametrize("label", ["北门", "靠近入口的另一边", "near the exit", "45°"])
def test_visual_labels_are_neither_attributes_nor_geometric_proof(label: str) -> None:
    """名称可以用于定位，但标签抄录和比较各有独立的证据。"""
    finding = {"subject": "展品", "bbox": [60, 20, 100, 120]}
    raw = {"findings": [{**finding, "basis": "可见标签", "value": label},
                        {**finding, "basis": "外观", "value": "磨砂"}],
           "positions": [{"subject": "展品", "reference": "门", "axis": "vertical"}]}
    fields, positions, warnings = _VisualAnswer.model_validate_json(json.dumps(raw), strict=True).evidence()
    assert [a.text for a in fields] == ["外观　展品：磨砂"]
    assert not positions and set(warnings) == {"visual_text_unverified", "visual_position_unavailable"}


def test_direction_is_computed_from_named_regions_never_an_answer_string() -> None:
    first = {"basis": "定位", "subject": "容器", "value": "", "bbox": [100, 700, 300, 900]}
    second = {"basis": "定位", "subject": "纸片", "value": "", "bbox": [155, 70, 310, 260]}
    query = {"subject": "容器", "reference": "纸片", "axis": "vertical"}
    raw = json.dumps({"findings": [second, first], "positions": [query]})
    _, positions, warnings = _VisualAnswer.model_validate_json(raw, strict=True).evidence()
    assert positions[0].direction == "下方" and not warnings
    for items in ([first], [first, second, {**first, "bbox": second["bbox"]}]):
        raw = json.dumps({"findings": items, "positions": [query]})
        _, positions, warnings = _VisualAnswer.model_validate_json(raw, strict=True).evidence()
        assert warnings and not positions
    with pytest.raises(ValueError):
        _VisualAnswer.model_validate_json(json.dumps({"findings": [first, second],
                                                      "positions": [{**query, "direction": "上方"}]}), strict=True)
