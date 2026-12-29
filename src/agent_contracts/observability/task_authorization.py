"""授权诊断的闭集元数据供产生端、完整日志清单与运行投影共同核验。"""

from __future__ import annotations

import re
from collections.abc import Mapping

from agent_contracts.observability.knowledge_read import (
    KNOWLEDGE_READ_DURATIONS,
    KNOWLEDGE_READ_METRICS,
)
from agent_contracts.tasks.models import TASK_READ_FAILURE_REASONS_V1

TASK_AUTHORIZATION_PHASES_V1 = frozenset({"execution_sources", "read_sources", "execution_identity", "execution_tool"})
TASK_AUTHORIZATION_FAILURE_CODE_V1 = "task_authorization_unavailable"
_TASK_REFERENCE = re.compile(r"task_[A-Za-z0-9_-]{1,120}\Z")


def is_task_authorization_failure_v1(value: Mapping[str, object]) -> bool:
    """只接受固定授权失败字段，原任务与轮次引用必须成对且保持相同任务身份。"""
    context = value.get("context")
    if (
        value.get("event_name") != "internal.failure"
        or value.get("operation_id") != "task.authorization"
        or value.get("status") != "failed"
        or "exception" not in value
        or not isinstance(context, Mapping)
    ):
        return False
    fields = set(context)
    required = {"component", "phase", "failure_code"}
    if not required <= fields or fields - required - {"object_ref", "execution_ref", "duration_ms", "reason_code"}:
        return False
    if "reason_code" in context and (
        not isinstance(context["reason_code"], str) or context["reason_code"] not in TASK_READ_FAILURE_REASONS_V1
    ):
        return False
    if context["failure_code"] != TASK_AUTHORIZATION_FAILURE_CODE_V1 or not _valid_identity(context):
        return False
    if "duration_ms" in context:
        duration_ms = context["duration_ms"]
        if type(duration_ms) is not int or not 0 <= duration_ms <= 2**53 - 1:
            return False
    return True


def _valid_identity(context: Mapping[str, object]) -> bool:
    """失败与计量事件共用阶段和关联身份，不接受自由文本或不成对的任务轮次。"""
    phase = context.get("phase")
    if (context.get("component") != "task.authorization" or not isinstance(phase, str)
            or phase not in TASK_AUTHORIZATION_PHASES_V1
            or ("object_ref" in context) != ("execution_ref" in context)):
        return False
    if "object_ref" in context:
        task_ref, execution_ref = context["object_ref"], context["execution_ref"]
        if not isinstance(task_ref, str) or _TASK_REFERENCE.fullmatch(task_ref) is None:
            return False
        if not isinstance(execution_ref, str) or re.fullmatch(
            re.escape(task_ref) + r"\.round\.[1-9][0-9]{0,18}", execution_ref
        ) is None:
            return False
    return True


def is_task_authorization_measurement_v1(value: Mapping[str, object]) -> bool:
    """核验第二版完整计量；版本、阶段字段、数值范围与任务身份均须闭合。"""
    context = value.get("context")
    if (value.get("event_name") != "task.authorization" or value.get("operation_id") != "task.authorization"
            or value.get("status") not in {"completed", "failed"} or not isinstance(context, Mapping)):
        return False
    version = context.get("measurement_version")
    if type(version) is not int or version != 2:
        return False
    expected = KNOWLEDGE_READ_METRICS | {
        "component", "phase", "object_ref", "execution_ref", "attempt_count", "duration_ms", "measurement_version",
    }
    if set(context) not in (expected, expected | {"reason_code"}):
        return False
    if "reason_code" in context and (
        value["status"] != "failed" or not isinstance(context["reason_code"], str)
        or context["reason_code"] not in TASK_READ_FAILURE_REASONS_V1
    ):
        return False
    if not _valid_identity(context):
        return False
    return all(type(context[key]) in ((int, float) if key in KNOWLEDGE_READ_DURATIONS else (int,))
               and 0 <= context[key] <= 2**53 - 1
               for key in KNOWLEDGE_READ_METRICS | {"duration_ms", "attempt_count"})
