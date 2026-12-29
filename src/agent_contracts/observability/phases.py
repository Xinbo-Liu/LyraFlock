"""受控任务的安全阶段计时；只记录固定阶段和引用，普通输出异常不影响业务执行。"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any, TypeGuard

WORKBENCH_UPLOAD_PHASES_V1 = frozenset({"upload_receive", "upload_prepare", "upload_to_import_end"})
RUNTIME_PHASES_V1 = WORKBENCH_UPLOAD_PHASES_V1 | frozenset({
    "dispatch", "import", "build", "parse", "vector_reuse", "embedding", "vector_write", "catalog_append",
    "evaluation", "revoke", "cleanup", "finalizing", "reconcile", "service", "authentication",
    "control_queue", "binding_verification", "resource_preparation", "cleanup_worker_wait", "cleanup_verification",
})
_RUNTIME_PHASE_STATES_V1 = frozenset({"started", "completed", "failed", "unknown"})
RUNTIME_PHASE_REASONS_V1 = frozenset({
    "log_forward_unavailable", "log_format_unregistered", "log_forward_truncated",
})
_RUNTIME_PHASE_REFERENCE_V1 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


def is_runtime_phase_record_v1(value: object) -> TypeGuard[dict[str, Any]]:
    """阶段写入与日志投影共用唯一格式，拒绝额外正文和任意字段。"""

    if not isinstance(value, dict) or not {"diagnostic", "phase", "state"} <= value.keys():
        return False
    if value.get("diagnostic") != "runtime_phase" or set(value) - {
        "diagnostic", "phase", "state", "duration_ms", "operation_ref", "task_ref", "attempt_ref", "reason",
    }:
        return False
    if not isinstance(value["phase"], str) or value["phase"] not in RUNTIME_PHASES_V1:
        return False
    if not isinstance(value["state"], str) or value["state"] not in _RUNTIME_PHASE_STATES_V1:
        return False
    for name in ("operation_ref", "task_ref", "attempt_ref"):
        if name in value and (
            not isinstance(value[name], str) or _RUNTIME_PHASE_REFERENCE_V1.fullmatch(value[name]) is None
        ):
            return False
    if "duration_ms" in value and (
        type(value["duration_ms"]) is not int or not 0 <= value["duration_ms"] < 2**53
    ):
        return False
    return "reason" not in value or (
        isinstance(value["reason"], str) and value["reason"] in RUNTIME_PHASE_REASONS_V1
    )


_operation: ContextVar[str | None] = ContextVar("runtime_phase_operation", default=None)
_attempt: ContextVar[str | None] = ContextVar("runtime_phase_attempt", default=None)
_task: ContextVar[str | None] = ContextVar("runtime_phase_task", default=None)


def write_runtime_phase_v1(phase: str, state: str, *, operation_ref: str | None = None,
                           duration_ms: int | None = None, reason: str | None = None) -> None:
    """只输出闭集元数据；无绑定操作的业务组件默认静默，避免改变其他 CLI 输出协议。"""
    reference = operation_ref or _operation.get()
    if reference is None:
        return
    record: dict[str, object] = {"diagnostic": "runtime_phase", "phase": phase, "state": state,
                                "operation_ref": reference}
    if (attempt_ref := _attempt.get()) is not None:
        record["attempt_ref"] = attempt_ref
    if (task_ref := _task.get()) is not None:
        record["task_ref"] = task_ref
    if duration_ms is not None:
        record["duration_ms"] = duration_ms
    if reason is not None:
        record["reason"] = reason
    if is_runtime_phase_record_v1(record):
        with suppress(Exception):
            sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
            sys.stderr.flush()


@contextmanager
def observe_runtime_phase_v1(
    phase: str, *, operation_ref: str | None = None, attempt_ref: str | None = None,
    task_ref: str | None = None,
) -> Iterator[None]:
    """嵌套阶段沿用操作、尝试和任务引用；completed 仅表示代码阶段返回，不是业务成功裁决。"""
    token = _operation.set(operation_ref) if operation_ref is not None else None
    attempt_token = _attempt.set(attempt_ref) if attempt_ref is not None else None
    task_token = _task.set(task_ref) if task_ref is not None else None
    try:
        started = time.monotonic()
        state = "failed"
        write_runtime_phase_v1(phase, "started")
        try:
            yield
            state = "completed"
        finally:
            write_runtime_phase_v1(phase, state, duration_ms=int((time.monotonic() - started) * 1000))
    finally:
        if token is not None:
            _operation.reset(token)
        if attempt_token is not None:
            _attempt.reset(attempt_token)
        if task_token is not None:
            _task.reset(task_token)
