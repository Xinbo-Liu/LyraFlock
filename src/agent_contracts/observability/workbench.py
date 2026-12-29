"""工作台诊断写入端与完整日志核验共用的失败事件合同。"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from agent_contracts.errors import ErrorCode
from agent_contracts.observability.http import ACTIVE_SOURCE_FAILURE_REASON_VALUES
from agent_contracts.observability.http_envelope import require_diagnostic_log_envelope_v1


class WorkbenchFailureV1(StrEnum):
    """工作台边界实际捕获并降级的固定失败，不接受调用方提供任意日志上下文。"""

    CONVERSATION_UNAVAILABLE = "conversation_unavailable"
    HTTP_UNHANDLED = "http_unhandled"
    KNOWLEDGE_READ = "knowledge_read"
    ACTIVE_SOURCES = "active_sources"
    KNOWLEDGE_COMMAND = "knowledge_command"
    OCR_HEARTBEAT = "ocr_heartbeat"
    OCR_CONSUMER = "ocr_consumer"


_FAILURE_FIELDS: Final[Mapping[WorkbenchFailureV1, tuple[str, str, str]]] = MappingProxyType(
    {
        WorkbenchFailureV1.CONVERSATION_UNAVAILABLE: (
            "business_workbench.conversation",
            "error_code",
            ErrorCode.SERVICE_NOT_READY.value,
        ),
        WorkbenchFailureV1.HTTP_UNHANDLED: ("business_workbench.http", "failure_stage", "unhandled"),
        WorkbenchFailureV1.KNOWLEDGE_READ: ("business_workbench.knowledge", "failure_stage", "knowledge_read"),
        WorkbenchFailureV1.ACTIVE_SOURCES: ("business_workbench.knowledge", "failure_stage", "knowledge_read"),
        WorkbenchFailureV1.KNOWLEDGE_COMMAND: ("business_workbench.knowledge", "failure_stage", "knowledge_command"),
        WorkbenchFailureV1.OCR_HEARTBEAT: ("business_workbench.ocr", "failure_stage", "heartbeat"),
        WorkbenchFailureV1.OCR_CONSUMER: ("business_workbench.ocr", "failure_stage", "consumer"),
    }
)


def workbench_failure_context(failure: WorkbenchFailureV1, reason_code: str | None) -> tuple[str, dict[str, str]]:
    operation, key, value = _FAILURE_FIELDS[failure]
    context: dict[str, str] = {key: value}
    if failure is WorkbenchFailureV1.ACTIVE_SOURCES:
        context["error_code"] = (
            reason_code if reason_code in ACTIVE_SOURCE_FAILURE_REASON_VALUES else "unexpected_exception"
        )
    elif reason_code is not None:
        raise ValueError("workbench_failure_reason_unexpected")
    return operation, context


def validate_workbench_failure_log_v1(value: Mapping[str, object]) -> bool:
    """工作台操作按自身语义核验；其他操作交回原 Owner，非法工作台声明不能继续回退。"""
    operation = value.get("operation_id")
    if (
        value.get("event_name") != "internal.failure"
        or not isinstance(operation, str)
        or not operation.startswith("business_workbench.")
    ):
        return False
    context = require_diagnostic_log_envelope_v1(value)
    if value["status"] != "failed" or value["level"] != "error" or "exception" not in value:
        raise ValueError("workbench_failure_log_unregistered")
    for failure, (owned, key, member) in _FAILURE_FIELDS.items():
        if operation != owned:
            continue
        expected: dict[str, object] = {key: member}
        if failure is WorkbenchFailureV1.ACTIVE_SOURCES:
            error_code = context.get("error_code")
            if not isinstance(error_code, str) or (
                error_code not in ACTIVE_SOURCE_FAILURE_REASON_VALUES and error_code != "unexpected_exception"
            ):
                continue
            expected["error_code"] = error_code
        if context == expected:
            return True
    raise ValueError("workbench_failure_log_unregistered")
