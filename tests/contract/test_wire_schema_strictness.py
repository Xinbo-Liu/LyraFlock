"""验证工作台输入与回答流的严格字段类型。"""

from datetime import UTC, datetime
from typing import Annotated

import pytest
from pydantic import Field, ValidationError

from agent_contracts.release_identity import APPLICATION_VERSION
from app.schemas.common import StrictSchema
from app.schemas.context import RequestedScope
from app.schemas.health import HealthData, HealthStatus
from app.schemas.response import ErrorCode, ErrorObject
from app.schemas.task_stream import TaskAnswerStreamEvent
from app.schemas.window import ConversationCreateRequest

type _WireCount = Annotated[int, Field(ge=0)]
type _WireSwitch = Annotated[bool, Field()]
type _WireChoice = _WireCount | _WireSwitch


class _CountRows(StrictSchema):
    """通过嵌套命名类型别名声明整数，而非只验证裸整数注解。"""

    counts: dict[str, list[_WireCount]]


@pytest.mark.parametrize("invalid_count", ("2", True, 2.0))
def test_named_aliases_preserve_exact_types_inside_containers(invalid_count: object) -> None:
    """类型别名仍保持原 wire 整数含义，不能被容器或 Annotated 隐藏后宽松转换。"""
    assert _CountRows.model_validate({"counts": {"read": [0, 2]}}).counts == {"read": [0, 2]}
    with pytest.raises(ValidationError, match="原始基础类型"):
        _CountRows.model_validate({"counts": {"read": [invalid_count]}})


def test_named_union_branches_preserve_exact_primitive_checks() -> None:
    """容器中联合分支仍逐层展开命名别名和 Annotated，不能把字符串或浮点整数强转为计数/开关。"""
    class ChoiceRows(StrictSchema):
        """承载两种显式基础 wire 类型的合成容器。"""

        choices: list[_WireChoice]

    accepted = ChoiceRows.model_validate({"choices": [2, True, False]})
    assert [type(item) for item in accepted.choices] == [int, bool, bool]
    for invalid in ("2", "true", 2.0, None):
        with pytest.raises(ValidationError, match="原始基础类型"):
            ChoiceRows.model_validate({"choices": [invalid]})



@pytest.mark.parametrize("invalid_timestamp", [0, 1784628000.0, "2026-07-20T10:00:00", datetime(2026,7,20)])
def test_wire_datetime_rejects_numeric_and_naive_inputs(invalid_timestamp: object) -> None:
    """维护探针拒绝未声明时区或隐式转换的时间。"""
    with pytest.raises(ValidationError):
        HealthData.model_validate({"service": "lyraflock", "version": APPLICATION_VERSION,
                                   "status": "ok", "checked_at": invalid_timestamp})


def test_wire_datetime_accepts_aware_string_and_internal_datetime() -> None:
    """内部时间对象和公开时间表示指向同一时刻。"""
    payload = {"service": "lyraflock", "version": APPLICATION_VERSION, "status": "ok"}
    now = datetime(2026, 7, 20, tzinfo=UTC)
    assert HealthData.model_validate({**payload, "checked_at": now.isoformat()}).checked_at == now
    assert HealthData.model_validate({**payload, "checked_at": now}).checked_at == now


def test_literal_enum_accepts_raw_json_value_and_internal_enum_member() -> None:
    """枚举 Literal 必须同时接受 JSON 原始值和应用内部枚举，不接受其他可转换类型。"""

    payload: dict[str, object] = {
        "service": "lyraflock",
        "version": APPLICATION_VERSION,
        "build_commit": "abc123def456",
        "build_time": "",
        "status": "ok",
        "checked_at": "2026-07-20T10:00:00Z",
    }

    assert HealthData.model_validate(payload).status is HealthStatus.OK
    assert (
        HealthData(
            service="lyraflock",
            version=APPLICATION_VERSION,
            build_commit="abc123def456",
            build_time="",
            status=HealthStatus.OK,
            checked_at=datetime(2026, 7, 20, 10, 0, tzinfo=UTC),
        ).status
        is HealthStatus.OK
    )
    with pytest.raises(ValidationError, match="原始基础类型"):
        HealthData.model_validate({**payload, "status": 1})
    assert datetime(2026, 7, 20, tzinfo=UTC).utcoffset() is not None


def test_requested_scope_is_required_bounded_and_unique() -> None:
    """requested_scope object 出现时必须显式给出至多 64 个唯一 Scope。"""

    with pytest.raises(ValidationError):
        RequestedScope.model_validate({})
    with pytest.raises(ValidationError):
        RequestedScope.model_validate({"scope_refs": ["ai.read", "ai.read"]})
    with pytest.raises(ValidationError):
        RequestedScope.model_validate({"scope_refs": [f"scope_{index}" for index in range(65)]})
    assert RequestedScope.model_validate({"scope_refs": []}).scope_refs == []


def test_only_workbench_conversation_preferences_are_public() -> None:
    """会话创建只声明受众和权限子集，额外字段必须在契约层拒绝。"""
    schema = ConversationCreateRequest.model_json_schema()
    assert set(schema["properties"]) == {"requested_scope", "knowledge_audience_kind"}
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize("change", [
    {"state": "unknown"}, {"delta_text": "a" * 4097}, {"sequence": 0},
    {"round_number": "1"}, {"event_type": "answer.reset", "delta_text": "不能带正文"},
    {"event_type": "round.finished", "state": "completed", "draft_ref": "draft_test"},
])
def test_answer_stream_enforces_payload_types_and_bounds(change: dict[str, object]) -> None:
    """正文流的任务、轮次、序号和事件载荷执行同一闭集合约。"""
    values = {"event_id": "answer_1", "task_ref": "task_test", "round_number": 1,
              "sequence": 1, "event_type": "answer.delta", "draft_ref": "draft_test",
              "delta_text": "草稿", "created_at": datetime.now(UTC), **change}
    with pytest.raises(ValidationError):
        TaskAnswerStreamEvent.model_validate(values)


def test_error_details_enforce_target_count_key_and_value_bounds() -> None:
    """统一错误详情拒绝空 object、非法键及超过 256 字符的值。"""

    for details in ({}, {"1field": "invalid"}, {"field": "x" * 257}):
        with pytest.raises(ValidationError):
            ErrorObject(code=ErrorCode.INTERNAL_ERROR, message="请求处理失败", details=details)
