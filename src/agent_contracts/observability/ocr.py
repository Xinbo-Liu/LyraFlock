"""OCR 尝试的安全阶段记录，供工作台日志与运维投影共同使用。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any, Literal, get_args

from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.observability.diagnostics import DiagnosticEmitter, DiagnosticEvent, DiagnosticEventName
from agent_contracts.observability.http_envelope import require_diagnostic_log_envelope_v1
from agent_contracts.plugins.ocr import OCR_AUTHORIZATION_REF, OcrBlock, OcrCell, OcrTable
from agent_contracts.plugins.ocr_capabilities import OcrAdapter

OcrPhase = Literal[
    "queue_wait", "admission_wait", "binding", "engine", "response", "validation", "result", "persistence", "cancel",
]
OcrStatus = Literal["completed", "cancelled", "rejected", "degraded", "succeeded", "failed"]
OcrFinishReason = Literal["stop", "length", "abort", "content_filter", "tool_calls", "other"]

_FIELD_NAMES = {"blocks", "findings", "basis", "statement"} | {
    member.name for model in (OcrBlock, OcrTable, OcrCell) for member in fields(model)
}
_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}")
_INDEX = re.compile(r"0|[1-9][0-9]{0,4}")


def ocr_field_path(location: tuple[str | int, ...]) -> str | None:
    """只保留合同字段与数组下标，额外属性等未知键止于其所属对象。"""
    parts = []
    for member in location[:8]:
        if isinstance(member, str) and member in _FIELD_NAMES:
            parts.append(member)
        elif type(member) is int and 0 <= member < 100_000:
            parts.append(str(member))
        else:
            break
    return "/" + "/".join(parts) if parts else None


def ocr_finish_reason(value: object) -> str | None:
    """归类引擎结束标记，服务返回的任意文本不会写入日志。"""
    if not isinstance(value, str):
        return None
    return value if value in get_args(OcrFinishReason) else "other"


@dataclass(frozen=True, slots=True, kw_only=True)
class OcrDiagnosticV1:
    """只表示发生过的阶段及其已知事实，缺省字段表示未观测。"""

    phase: OcrPhase
    reason: str | None = None
    field_path: str | None = None
    duration_ms: int | None = None
    batch_ref: str | None = None
    image_ref: str | None = None
    request_trace_id: str | None = None
    adapter: OcrAdapter | None = None
    mode: Literal["off", "on"] | None = None
    configuration_revision: int | None = None
    deployment_revision: str | None = None
    timeout_ms: int | None = None
    max_output_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    finish_reason: OcrFinishReason | None = None
    content_present: bool | None = None
    block_count: int | None = None
    unsupported_blocks: int | None = None
    equation_blocks: int | None = None

    def __post_init__(self) -> None:
        if self.phase not in get_args(OcrPhase) or self.adapter not in (None, *get_args(OcrAdapter)) \
                or self.mode not in (None, "off", "on") \
                or self.finish_reason not in (None, *get_args(OcrFinishReason)):
            raise ValueError("ocr_diagnostic_category_invalid")
        if self.reason is not None and (
            not isinstance(self.reason, str) or not _CODE.fullmatch(self.reason)
            or not is_safe_trace_reference(self.reason)
        ):
            raise ValueError("ocr_diagnostic_reason_invalid")
        if self.field_path is not None and (
            not isinstance(self.field_path, str) or not self.field_path.startswith("/")
            or not 2 <= len(self.field_path) <= 128 or self.field_path.count("/") > 8
            or any(part not in _FIELD_NAMES and not _INDEX.fullmatch(part) for part in self.field_path[1:].split("/"))
        ):
            raise ValueError("ocr_diagnostic_path_invalid")
        for name in ("batch_ref", "image_ref"):
            if (reference := getattr(self, name)) is not None:
                require_uuidv7_v1(reference, field_name=name)
        if self.request_trace_id is not None and not is_safe_trace_reference(self.request_trace_id):
            raise ValueError("ocr_diagnostic_request_reference_invalid")
        if self.deployment_revision is not None and (
            not isinstance(self.deployment_revision, str) or not re.fullmatch(r"[0-9a-f]{64}", self.deployment_revision)
        ):
            raise ValueError("ocr_diagnostic_revision_invalid")
        if self.content_present is not None and type(self.content_present) is not bool:
            raise ValueError("ocr_diagnostic_content_flag_invalid")
        for count in (
            self.duration_ms, self.configuration_revision, self.timeout_ms, self.max_output_tokens,
            self.output_tokens, self.reasoning_tokens, self.block_count, self.unsupported_blocks, self.equation_blocks,
        ):
            if count is not None and (type(count) is not int or not 0 <= count <= 2**53 - 1):
                raise ValueError("ocr_diagnostic_count_invalid")

    def metadata(self) -> dict[str, object]:
        """返回固定字段；缺少的用量、正文标志和位置保持缺省。"""
        return {item.name: value for item in fields(self) if (value := getattr(self, item.name)) is not None}


def emit_ocr_phase(
    emitter: DiagnosticEmitter | None, trace_id: str, phase: OcrPhase, status: OcrStatus, **metadata: Any,
) -> None:
    """在判定点尽力记录一条阶段结果，诊断故障不改变业务控制流。"""
    if emitter is None or not is_safe_trace_reference(trace_id):
        return
    try:
        details = OcrDiagnosticV1(phase=phase, **metadata)
        emitter(DiagnosticEvent(
            DiagnosticEventName.OCR_PHASE, trace_id, OCR_AUTHORIZATION_REF, status, details.metadata(),
        ))
    except Exception:
        return


def read_ocr_diagnostic_v1(value: Mapping[str, object]) -> OcrDiagnosticV1:
    """日志查询和保留校验共用同一事件与上下文合同。"""
    context: Mapping[str, Any] = require_diagnostic_log_envelope_v1(value)
    if (
        value["event_name"] != DiagnosticEventName.OCR_PHASE or value["operation_id"] != OCR_AUTHORIZATION_REF
        or value["status"] not in get_args(OcrStatus) or not is_safe_trace_reference(value["trace_id"])
        or "exception" in value
    ):
        raise ValueError("ocr_diagnostic_event_invalid")
    try:
        return OcrDiagnosticV1(**context)
    except TypeError:
        raise ValueError("ocr_diagnostic_context_invalid") from None
