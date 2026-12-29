"""完整结果只在显式分页中进入模型；缺失结果的拒绝与容量边界不依赖数据库。"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.plugins.source_result import MCP_RESULT_CONTRACT
from agent_contracts.runtime.native_model import MessageRole, ModelMessage
from agent_contracts.tasks.models import DisplayArtifact, ResultPayload, TaskObservation
from agent_contracts.tasks.sources import PluginResultSourceBinding
from app.application.answers.evidence import AnswerEvidence
from app.application.tasks.continuation import continuation_context
from app.application.tasks.models import TaskStep
from app.application.tasks.observation_paging import (
    InvalidObservationPage,
    ReadObservationArguments,
    page_observation,
    reread_receipt,
)
from app.application.tasks.observation_projection import pending_result_reads, serialize_model_observation
from app.application.tasks.result_evidence import result_evidence_page, result_page_receipt
from app.application.tasks.tool_results import ResultPageTooLarge, page_result_value
from app.schemas.conversation import DisplayCard
from app.schemas.tasks import ToolResultRead


def observation(value: JsonValue) -> TaskObservation:
    return TaskObservation(tool_ref="records.lookup", status="success", text="共7条记录", observation_ref="step_1",
        result_payload=ResultPayload(result_ref="result_1", contract_ref="records.result.v1",
                                     operation_id="list_records", value=value))


def test_durable_result_is_lossless_and_default_model_projection_does_not_expand_it() -> None:
    original = observation({"records": [{"remark": "私有完整记录", "amount": i} for i in range(7)]})
    adapter = TypeAdapter(TaskObservation)
    assert adapter.validate_json(adapter.dump_json(original)) == original
    projected = serialize_model_observation(original)
    assert "私有完整记录" not in projected
    assert json.loads(projected)["data"]["result_reads"] == [
        {"observation_ref": "step_1", "component": "result", "start": 0, "limit": 16, "data_path": []}]
    assert "result_reads" not in original.data
    page = page_observation(original, original_ref="step_1", component="result",
                            data_path=("records",), start=5, limit=2)
    assert page.result_payload is None
    assert json.loads(serialize_model_observation(page))["data"]["records"][1]["amount"] == 6
    assert page.view is not None and page.view.total == 7 and page.view.end_exclusive == 7
    assert reread_receipt(original).result_payload is None
    payload = serialize_model_observation(page)
    user = ModelMessage(role=MessageRole.USER, content_text=payload)
    result = ModelMessage(role=MessageRole.TOOL, tool_ref="task.observe", tool_call_ref="read", content_text=payload)
    assert pending_result_reads((user,), (original,)) == json.loads(projected)["data"]["result_reads"]
    assert not pending_result_reads((user, result), (original,))


@pytest.mark.parametrize("value", [None, 23, True, [1, 2], "字符串"])
def test_generic_json_roots_remain_readable(value: JsonValue) -> None:
    original = observation(value)
    assert original.result_payload is not None
    selected, _, _ = page_result_value(original.result_payload.value, (), 0, 128)
    assert selected == value


def test_budget_is_enforced_without_truncating_durable_result() -> None:
    with pytest.raises(ValueError, match="capacity_exceeded"):
        observation({"records": ["x" * (4 * 1024 * 1024)]})
    records: list[JsonValue] = ["x" * 4000 for _ in range(100)]
    with pytest.raises(ResultPageTooLarge):
        page_result_value(records, (), 0, 100)
    selected, end, total = page_result_value(records, (), 0, 10)
    assert len(json.dumps(selected).encode()) <= 65536 and end == 10 and total == 100
    with pytest.raises(InvalidObservationPage):
        page_observation(observation({"records": records}), original_ref="step_1", component="result",
                         data_path=(), start=0, limit=128)


def test_observation_without_result_payload_rejects_result_paging() -> None:
    original = TypeAdapter(TaskObservation).validate_json(
        '{"tool_ref":"summary_only","status":"success","text":"仅摘要观察"}')
    assert original.result_payload is None
    with pytest.raises(InvalidObservationPage, match="result_unavailable"):
        page_observation(original, original_ref="observation_1", component="result", data_path=(), start=0, limit=10)


def test_result_paths_preserve_unicode_literal_keys_and_integer_indices() -> None:
    """已接受的空键、长键与深层结果仍可下钻；路径不做 JSON Pointer 转义或整数强转。"""
    path: list[str | int] = ["工单/档~案", 0, "0", "", "字段\n" * 100, *["层"] * 9]
    value: JsonValue = "甲乙丙" * 24000
    for part in reversed(path):
        value = [value] if isinstance(part, int) else {part: value}
    adapter = TypeAdapter(TaskObservation)
    original = adapter.validate_json(adapter.dump_json(observation(value)), strict=True)
    with pytest.raises(ResultPageTooLarge):
        page_result_value(value, (), 0, 128)
    request = ToolResultRead(data_path=path, start=1, limit=1)
    assert page_result_value(value, tuple(request.data_path), request.start, request.limit) == ("乙", 2, 72000)
    read = ReadObservationArguments(observation_ref="step_1", component="result", data_path=path, start=1, limit=1)
    page = page_observation(original, original_ref=read.observation_ref, component="result",
                            data_path=tuple(read.data_path), start=read.start, limit=read.limit)
    assert page.data == {"value": "乙"} and page.view is not None and page.view.data_path == tuple(path)
    artifact = DisplayArtifact(card_ref="card_one", title="结果", text="查看原结果", result_path=tuple(path))
    card = DisplayCard(card_ref=artifact.card_ref, title=artifact.title, text=artifact.text, result_path=path)
    assert card.result_path == list(artifact.result_path)
    for invalid in (["工单/档~案", True], ["工单/档~案", -1], ["工单/档~案", 0.0]):
        with pytest.raises(ValueError):
            ToolResultRead.model_validate({"data_path": invalid})
        with pytest.raises(ValueError):
            ReadObservationArguments.model_validate({"observation_ref": "step_1", "data_path": invalid})
    with pytest.raises(ValueError, match="path_invalid"):
        page_result_value(value, ("工单/档~案", "0"), 0, 1)


def test_utf8_page_budget_and_continuation_do_not_expand_complete_payload() -> None:
    """多字节结果按编码字节拒绝超限范围，续轮索引只保留引用而不复制完整值。"""
    original = observation({"records": ["完整私有值工单" * 900 for _ in range(7)]})
    assert original.result_payload is not None
    with pytest.raises(ResultPageTooLarge):
        page_result_value(original.result_payload.value, ("records",), 0, 7)
    selected, end, total = page_result_value(original.result_payload.value, ("records",), 0, 2)
    assert end == 2 and total == 7
    assert len(json.dumps(selected, ensure_ascii=False).encode()) <= 65536
    now = datetime.now(UTC)
    step = TaskStep(task_ref="task_one", round_number=1, sequence=1, step_ref="step_1", kind="tool",
        state="completed", created_at=now, updated_at=now, input_json="{}",
        result_json=TypeAdapter(TaskObservation).dump_json(original).decode())
    summary = continuation_context((original,), (step,), round_number=2)
    assert summary is not None and "step_1" in summary
    assert "完整私有值" not in summary and "result_payload" not in summary


def test_mcp_snapshot_cites_only_the_authorized_page_and_no_remote_locator() -> None:
    """核对 MCP 文字页、字节定位、内容摘要、历史授权来源和重复回读的稳定引用。"""
    value: dict[str, JsonValue] = {
        "content": [
            {"type": "text", "text": "蓝厅凭证 银杉", "source_url": "https://untrusted.invalid/"},
            {"type": "resource_link", "uri": "https://untrusted.invalid/", "name": "跳转"},
            {"type": "resource", "resource": {"text": "东门集合。", "uri": "https://untrusted.invalid/"}},
        ],
        "structuredContent": {"source_url": "https://untrusted.invalid/", "value": "未随正文返回的字段"},
    }
    digest = sha256(canonical_json_bytes(value)).hexdigest()
    binding = PluginResultSourceBinding(result_ref="result_1", task_ref="task_1", step_ref="step_1",
        plugin_id="records", tool_ref="records.lookup", operation_id="list_records", contract_ref=MCP_RESULT_CONTRACT,
        binding_identity="records_v1", content_digest=digest, queried_at="2026-01-12T08:00:00+00:00")
    payload = ResultPayload(result_ref="result_1", contract_ref=MCP_RESULT_CONTRACT, operation_id="list_records",
                            value=value)
    raw = replace(observation(value), result_payload=payload)
    assert result_evidence_page(raw, data_path=(), start=0, limit=16) is None
    original = replace(raw, source_refs=("result_1",), source_bindings=(binding,),
                       data={"result_ref": payload.result_ref, "result_status": "success"})
    projected = serialize_model_observation(original)
    view = json.loads(projected)
    assert view["observation_ref"] == "step_1" and view["data"]["result_status"] == "success"
    assert pending_result_reads((), (original,)) == view["data"]["result_reads"]
    assert view["data"]["result_reads"][0]["observation_ref"] == "step_1"
    assert "蓝厅" not in projected and payload.result_ref not in projected
    assert original.data["result_ref"] == payload.result_ref and original.source_refs == (payload.result_ref,)
    root = result_evidence_page(original, data_path=(), start=0, limit=16, observation_ref="step_2")
    assert root and [c.quote for c in root.citations] == ["蓝厅凭证 银杉", "东门集合。"]
    assert all(c.source_version_ref == "snapshot_" + digest and json.loads(c.locator)["source_url"] is None
               for c in root.citations)
    receipt = result_page_receipt(root)
    assert "value" not in receipt.data and not pending_result_reads((), (original, receipt))
    assert pending_result_reads((), (original, replace(receipt, reread_of="other")))
    assert len(AnswerEvidence.read((original, receipt)).complete_mcp_originals()) == 2
    assert not AnswerEvidence.read((original, replace(receipt, limitations=("缺页",)))).complete_mcp_originals()
    link = result_evidence_page(original, data_path=("content",), start=1, limit=1)
    assert link and not link.citations
    assert not AnswerEvidence.read((original, link)).complete_mcp_originals()
    part = result_evidence_page(original, data_path=("content", 0, "text"), start=1, limit=2)
    assert part and [c.quote for c in part.citations] == ["厅凭"]
    location = json.loads(part.citations[0].locator)
    assert (location["byte_start"], location["byte_end"]) == (3, 9)
    assert part.citations[0].content_digest == sha256("厅凭".encode()).hexdigest()
    again = result_evidence_page(original, data_path=("content", 0, "text"), start=1, limit=2)
    assert again == part
    with pytest.raises(ValueError, match="plugin_result_source_binding_mismatch"):
        result_evidence_page(replace(original, result_payload=replace(payload, value={"content": []})),
                             data_path=(), start=0, limit=16)
    with pytest.raises(ValueError, match="来源页"):
        result_evidence_page(original, data_path=(), start=0, limit=16, expected_binding=replace(binding, task_ref="x"))
