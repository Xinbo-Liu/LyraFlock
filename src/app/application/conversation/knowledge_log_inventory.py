"""应用进程独立核每一条宿主原始日志，只接受当前登记的元数据与安全异常。"""

from __future__ import annotations

import io
import re
from collections.abc import Callable, Mapping
from typing import BinaryIO

from agent_contracts.foundation.references import is_structured_log_reference, is_wire_safe_reference
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.diagnostics import DiagnosticEventName, project_diagnostic_metadata_v1
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from agent_contracts.observability.http_envelope import (
    diagnostic_http_context_fields_v1,
    require_diagnostic_log_envelope_v1,
    require_private_log_exception_v1,
    require_structured_log_base_v1,
)
from agent_contracts.observability.ocr import read_ocr_diagnostic_v1
from agent_contracts.observability.retained_streams import (
    MAX_RETAINED_BYTES,
    RetainedLogInventory,
    measure_retained_streams,
)
from agent_contracts.observability.runtime_logs import UVICORN_LIFECYCLE_MESSAGES_V1
from agent_contracts.observability.service_logs import (
    is_uvicorn_request_warning_v1,
    require_caddy_metadata_v1,
    require_third_party_metadata_v1,
    third_party_log_identity_v1,
)
from agent_contracts.observability.task_authorization import (
    is_task_authorization_failure_v1,
    is_task_authorization_measurement_v1,
)
from app.application.conversation.knowledge_external_inventory import ApplicationExternalDeletionObservationV1

_BASE_FIELDS = {"timestamp", "level", "logger", "message"}
_STARTUP_MESSAGES = UVICORN_LIFECYCLE_MESSAGES_V1 | frozenset(
    {
        "Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)",
        "runtime_error_details_withheld",
    }
)
_INTERNAL_STAGES = frozenset(
    {
        "execution_cleanup_after_durable_commit",
        "heartbeat_cleanup",
        "durable_replay",
        "request_lease_release",
        "idempotency_failure_cleanup",
        "cancelled_reservation_cleanup",
        "periodic_maintenance",
        "unhandled",
    }
)


def validate_application_retained_logs_v1(
    *, service_code: str, stdout: str, stderr: str,
) -> RetainedLogInventory:
    """按已登记的服务语法验证标准输出和标准错误。"""
    return _validate_embedded_logs(stdout, stderr, _record_validator(service_code))


def _validate_embedded_logs(stdout: str, stderr: str, validator: Callable[[str], None]) -> RetainedLogInventory:
    """内嵌日志和分帧日志使用同一逐行检查与摘要算法。"""
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        raise ValueError("application_logs_invalid")
    error, output = stderr.encode("utf-8"), stdout.encode("utf-8")
    return measure_retained_streams(io.BytesIO(error), len(error), io.BytesIO(output), len(output),
                                    validate_record=validator)


def _record_validator(
    service: str, validate: Callable[[Mapping[str, object]], None] | None = None,
) -> Callable[[str], None]:
    """按安装登记的服务选择元数据验证器，严格 JSON 拒绝重复键和非有限数字。"""
    if service not in {"backend", "gateway"}:
        raise ValueError("application_logs_invalid")
    check = validate or (require_backend_log_metadata_v1 if service == "backend" else require_caddy_metadata_v1)

    def require_record(text: str) -> None:
        value = loads_strict_json(text)
        if not isinstance(value, Mapping):
            raise ValueError("application_log_record_unregistered")
        check(value)

    return require_record


def require_backend_log_metadata_v1(value: Mapping[str, object]) -> None:
    """复用既有机器事件关系，并额外限制完整外层与 context 字段集合。"""
    if is_failure_location_record_v1(value) or is_uvicorn_request_warning_v1(value):
        return
    if third_party_log_identity_v1(value.get("logger")) is not None:
        require_third_party_metadata_v1(value)
        return
    if value.get("logger") == "uvicorn.error" and set(value) == _BASE_FIELDS | {"exception"}:
        require_structured_log_base_v1(value)
        # formatter 已把异常正文替换为固定标记；只接受同一安全位置协议。
        if value.get("message") != "runtime_exception":
            raise ValueError("application_log_record_unregistered")
        require_private_log_exception_v1(value["exception"])
        return
    if value.get("logger") == "uvicorn.error" and set(value) == _BASE_FIELDS:
        require_structured_log_base_v1(value)
        message = value.get("message")
        if isinstance(message, str) and (
            message in _STARTUP_MESSAGES
            or re.fullmatch(r"(?:Started|Finished) server process \[[1-9][0-9]{0,9}\]", message)
        ):
            return
        raise ValueError("application_startup_log_unregistered")
    context = require_diagnostic_log_envelope_v1(value)
    event = value["event_name"]
    if event == "conversation.input":
        if set(context) == {"conversation_id"} and is_wire_safe_reference(context["conversation_id"]):
            return
        if (
            set(context) == {"conversation_id", "input_characters"}
            and is_wire_safe_reference(context["conversation_id"])
            and type(context["input_characters"]) is int
            and 0 <= context["input_characters"] <= 2**53 - 1
        ):
            return
    elif event == "task.authorization":
        if is_task_authorization_measurement_v1(value):
            return
    elif event == "internal.failure":
        if is_task_authorization_failure_v1(value):
            return
        if (
            value["operation_id"] == "task.execution" and value["status"] == "failed" and "exception" in value
            and set(context) == {"failure_stage", "agent_task_ref"}
            and context["failure_stage"] in {"unhandled", "execution_timeout"}
            and is_structured_log_reference("agent_task_ref", context["agent_task_ref"])
        ):
            return
        if value["level"] == "error" and value["status"] == "failed" and "exception" in value:
            if (
                isinstance(value["operation_id"], str)
                and re.fullmatch(r"plugin\.mcp\.startup(?:\.[A-Za-z][A-Za-z0-9_.-]{0,63})?", value["operation_id"])
                and set(context) in ({"failure_stage", "reason_code"},
                                     {"failure_stage", "reason_code", "upstream_reason"})
                and context["failure_stage"] == "tls"
                and isinstance(context["reason_code"], str)
                and re.fullmatch(r"tls_failed|verify_[0-9]{1,5}", context["reason_code"])
                and ("upstream_reason" not in context or (
                    isinstance(context["upstream_reason"], str)
                    and re.fullmatch(r"[a-z0-9_]{1,96}", context["upstream_reason"])
                ))
            ):
                return
            if (
                set(context) == {"failure_stage"}
                and context["failure_stage"] in (
                    "capacity_inspection", "durable_terminal_read_after_cancellation",
                    "work_lease_release_setup", "work_lease_release",
                )
                and (context["failure_stage"] != "capacity_inspection"
                     or value["operation_id"] == "storage.readiness.capacity")
            ):
                return
            if set(context) == {"component", "failure_stage"}:
                if context["component"] == "safe_upstream" and (
                    context["failure_stage"] in ("request_release", "response_close")
                    or (context["failure_stage"] == "client_close"
                        and value["operation_id"] == "safe_upstream.client.close")
                ):
                    return
                if (
                    context["component"] == "model.provider"
                    and context["failure_stage"] in ("isolated_call_terminal", "response_contract")
                    and is_structured_log_reference("invocation_ref", value["operation_id"])
                ):
                    return
        if (
            set(context) in ({"failure_stage"}, {"failure_stage", "conversation_id"})
            and context["failure_stage"] in _INTERNAL_STAGES
            and ("conversation_id" not in context or is_wire_safe_reference(context["conversation_id"]))
        ):
            return
        if (
            set(context) == {"conversation_ref"}
            and is_structured_log_reference("conversation_ref", context["conversation_ref"])
            and value["operation_id"] == "knowledge_message_execution"
            and value["status"] == "failed"
            and "exception" in value
        ):
            return
    elif event == DiagnosticEventName.OCR_PHASE:
        read_ocr_diagnostic_v1(value)
        return
    elif event in {
        "upstream.http.request",
        "upstream.http.response",
        "frontend.diagnostic",
        "model.gateway.phase",
        "model.provider.request",
        "model.provider.response",
        "task.answer.stream",
    }:
        if context == project_diagnostic_metadata_v1(context):
            return
    elif diagnostic_http_context_fields_v1(value, context) is not None:
        return
    raise ValueError("application_log_context_unregistered")


def verify_application_external_log_observation_v1(
    value: Mapping[str, object], raw_stream: BinaryIO | None = None,
    *, upload_identity: tuple[str, str] | None = None,
    workbench_validators: Mapping[str, Callable[[Mapping[str, object]], None]] | None = None,
) -> ApplicationExternalDeletionObservationV1:
    """核对固定只读文件中的全部日志及宿主摘要，为 PostgreSQL 清退维护形成严格外部观察。

    参数:
        value（Mapping[str, object]）表示原任务宿主完整观察与两服务的原 stdout/stderr。

    返回:
        ApplicationExternalDeletionObservationV1: 仅所有原行通过应用字段职责验证后形成的观察。
    """
    field = "retained_lengths" if raw_stream is not None else "retained_logs"
    if (upload_identity is None) != (workbench_validators is None):
        raise ValueError("application_maintenance_upload_binding_mismatch")
    if set(value) != {"observation", field}:
        raise ValueError("application_log_observation_fields_invalid")
    observation, logs = value["observation"], value[field]
    if not isinstance(observation, Mapping) or not isinstance(logs, Mapping) or set(logs) != {"backend", "gateway"}:
        raise ValueError("application_log_observation_fields_invalid")
    verified = dict(observation)
    total = 0
    for service in ("backend", "gateway"):
        streams, metadata = logs[service], observation.get(service)
        if (
            not isinstance(streams, Mapping)
            or set(streams) != {"stdout", "stderr"}
            or not isinstance(metadata, Mapping)
            or metadata.get("log_validation") != "complete_raw_logs_only"
        ):
            raise ValueError("application_log_observation_streams_invalid")
        out, err = streams["stdout"], streams["stderr"]
        validator = _record_validator(service, workbench_validators[service] if workbench_validators else None)
        if raw_stream is None:
            if not isinstance(out, str) or not isinstance(err, str):
                raise ValueError("application_log_observation_streams_invalid")
            checked = _validate_embedded_logs(out, err, validator)
        else:
            if type(out) is not int or type(err) is not int or total + out + err > MAX_RETAINED_BYTES:
                raise ValueError("application_retained_log_lengths_invalid")
            checked = measure_retained_streams(raw_stream, err, raw_stream, out,
                                               validate_record=validator)
            total += checked.byte_count
        if (
            metadata.get("log_content_digest") != checked.content_digest
            or metadata.get("log_byte_count") != checked.byte_count
            or metadata.get("log_record_count") != checked.record_count
        ):
            raise ValueError("application_log_observation_digest_mismatch")
        verified[service] = {**metadata, "log_validation": "complete_registered_metadata_only"}
    if raw_stream is not None and raw_stream.read(1):
        raise ValueError("application_retained_log_trailing_bytes")
    result = ApplicationExternalDeletionObservationV1.from_object(verified)
    staging = result.staging
    observed_upload = (staging.root_device, staging.root_inode) if staging is not None else None
    if observed_upload != upload_identity:
        raise ValueError("application_maintenance_upload_binding_mismatch")
    return result
