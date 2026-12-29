"""实际格式化的工作台失败日志必须能通过独立维护校验，正文或语义混淆仍拒绝。"""

import asyncio
import copy
import io
import json
import logging
from collections.abc import Mapping
from pathlib import Path

import pytest
from starlette.applications import Starlette
from uvicorn import server as uvicorn_server
from uvicorn.config import Config
from uvicorn.protocols.http.h11_impl import H11Protocol

from agent_contracts.deployment.native_application import NativeApplicationServiceV1
from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName
from agent_contracts.observability.ocr import OcrDiagnosticV1, emit_ocr_phase
from agent_contracts.observability.runtime_logs import project_source_runtime_log_message_v1
from agent_contracts.observability.workbench import validate_workbench_failure_log_v1
from agent_contracts.plugins.ocr import OCR_AUTHORIZATION_REF
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.observability.diagnostics import emit_diagnostic, emit_internal_failure
from app.observability.health import ObservabilityEmitResult
from app.observability.logger import (
    DIAGNOSTIC_LOGGER_NAME,
    JsonRedactingFormatter,
    _FailOpenStreamHandler,
)
from business_workbench.diagnostic_events import (
    WorkbenchFailureV1,
    emit_workbench_failure_v1,
)
from deploy.workbench_host.native_logs import validate_native_log_message_v1
from tests.unit.lyraflock_server.installation_support import installation_for


@pytest.fixture
def emitted_failures(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """使用真正诊断 emitter 与 formatter；仅替换日志输出目的地，不自造诊断内容。"""
    stream = io.StringIO()
    logger = logging.Logger(DIAGNOSTIC_LOGGER_NAME, logging.DEBUG)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonRedactingFormatter())
    logger.addHandler(handler)
    monkeypatch.setattr("app.observability.diagnostics._LOGGER", logger)
    for failure in WorkbenchFailureV1:
        emit_workbench_failure_v1(RuntimeError("private-original-document-text"),
                                  trace_id="trc_" + "a" * 32, failure=failure)
    lines = stream.getvalue().splitlines()
    assert len(lines) == len(WorkbenchFailureV1)
    assert "private-original-document-text" not in stream.getvalue()
    return [json.loads(line) for line in lines]


def _capture_logger(monkeypatch: pytest.MonkeyPatch, name: str) -> io.StringIO:
    """把指定生产 logger 的真实 formatter 输出导向测试内存流。"""
    stream = io.StringIO()
    logger = logging.Logger(name, logging.DEBUG)
    handler = _FailOpenStreamHandler(stream)
    handler.setFormatter(JsonRedactingFormatter())
    logger.addHandler(handler)
    if name == DIAGNOSTIC_LOGGER_NAME:
        monkeypatch.setattr("app.observability.diagnostics._LOGGER", logger)
    else:
        monkeypatch.setattr(uvicorn_server, "logger", logger)
    return stream


def _check_native(value: dict[str, object], root: Path) -> None:
    """原生校验消费真实工作台安装形状，无 systemd、journal 或网络替身。"""
    installation = installation_for(root, caddy_executable=root / "caddy")
    service = NativeApplicationServiceV1("backend", "fixture.service", "/etc/systemd/system/fixture.service",
                                         "sha256:" + "a" * 64, 1041, 1041)
    validate_native_log_message_v1(json.dumps(value), service=service, installation=installation,
                                   uid=str(service.uid), process_name="python")


def test_all_emitted_workbench_failures_are_valid_retained_metadata(
    emitted_failures: list[dict[str, object]], tmp_path: Path,
) -> None:
    """登记失败共用同一语义，真实输出可进入安全日志投影及后续权限清理。"""
    for value in emitted_failures:
        assert validate_workbench_failure_log_v1(value)
        _check_native(value, tmp_path)
        projected = project_source_runtime_log_message_v1(json.dumps(value), source="workbench", process_name="python")
        assert projected["event"] == "internal.failure" and projected["parse_status"] == "registered"
        assert projected["level"] == "error"


def test_ocr_validation_diagnostics_survive_retention_without_untrusted_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """应用写入、保留校验和诊断投影共用同一安全记录。"""
    output = _capture_logger(monkeypatch, DIAGNOSTIC_LOGGER_NAME)
    trace_id = "trc_" + "a" * 32
    emit_ocr_phase(emit_diagnostic, trace_id, "validation", "failed",
                   reason="ocr_table_structure_invalid", field_path="/blocks/0/table")
    line, = output.getvalue().splitlines()
    observed = json.loads(line)
    _check_native(observed, tmp_path)
    projected = project_source_runtime_log_message_v1(line, source="workbench", process_name="python")
    assert projected["trace_id"] == trace_id and projected["level"] == "error"
    assert projected["ocr"] == OcrDiagnosticV1(
        phase="validation", reason="ocr_table_structure_invalid", field_path="/blocks/0/table",
    )
    rejected = emit_diagnostic(DiagnosticEvent(
        DiagnosticEventName.OCR_PHASE, trace_id, OCR_AUTHORIZATION_REF, "failed",
        {"phase": "validation"}, exception=ValueError("fixture"),
    ))
    assert rejected is ObservabilityEmitResult.INVALID_EVENT
    assert output.getvalue().splitlines() == [line]
    observed["context"]["field_path"] = "/blocks/0/private-input-marker"
    assert project_source_runtime_log_message_v1(json.dumps(observed), source="workbench", process_name="python") == {
        "parse_status": "malformed",
    }
    with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
        _check_native(observed, tmp_path)


def test_workbench_failure_owner_leaves_other_diagnostic_events_to_their_owner(
    emitted_failures: list[dict[str, object]],
) -> None:
    """HTTP 与模型诊断仍由自己的事件合同解释，不能因操作引用前缀相同就被失败规则接管。"""
    for event in ("model.gateway.phase", "operation.completed"):
        value = {**emitted_failures[0], "event_name": event}
        assert validate_workbench_failure_log_v1(value) is False
    assert validate_workbench_failure_log_v1({**emitted_failures[0], "operation_id": "conversation.replay"}) is False


@pytest.mark.parametrize("alteration", ("body", "exception_body", "operation", "stage", "level", "state", "message"))
def test_workbench_failure_validation_rejects_payload_and_mixed_semantics(
    alteration: str, emitted_failures: list[dict[str, object]], tmp_path: Path,
) -> None:
    """不能借固定失败标签携带正文、自由异常，或混用其他操作的原因与终态。"""
    for original in emitted_failures:
        value = copy.deepcopy(original)
        if alteration == "body":
            context = value["context"]
            assert isinstance(context, Mapping)
            value["context"] = {**context, "request_body": "private-document"}
        elif alteration == "exception_body":
            exception = value["exception"]
            assert isinstance(exception, Mapping)
            value["exception"] = {**exception, "message": "private-document"}
        elif alteration == "operation":
            value["operation_id"] = "business_workbench.unknown"
        elif alteration == "stage":
            value["context"] = {"failure_stage": "unknown_workbench_stage"}
        elif alteration == "level":
            value["level"] = "info"
        elif alteration == "state":
            value["status"] = "completed"
        else:
            value["message"] = "private-document"
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            _check_native(value, tmp_path)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("waiting_for", "expected_message"),
    (
        ("connections", "Waiting for connections to close. (CTRL+C to force quit)"),
        ("background_tasks", "Waiting for background tasks to complete. (CTRL+C to force quit)"),
    ),
)
async def test_current_uvicorn_shutdown_wait_lines_are_safe_native_lifecycle_metadata(
    waiting_for: str,
    expected_message: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """运行当前 Uvicorn server 等待路径，核 formatter、宿主清单与工作台投影一致。"""
    server = uvicorn_server.Server(Config(Starlette(), lifespan="off"))
    server.servers = []
    release_background_task = asyncio.Event()
    background_task: asyncio.Task[None] | None = None
    if waiting_for == "connections":
        protocol = H11Protocol(
            server.config,
            server.server_state,
            {},
            asyncio.get_running_loop(),
        )
        server.server_state.connections.add(protocol)
    else:
        async def pending_background_task() -> None:
            await release_background_task.wait()

        background_task = asyncio.create_task(pending_background_task())
        server.server_state.tasks.add(background_task)
    stream = _capture_logger(monkeypatch, "uvicorn.error")

    async def finish_wait(_delay: float) -> None:
        server.server_state.connections.clear()
        server.server_state.tasks.clear()
        release_background_task.set()

    monkeypatch.setattr(asyncio, "sleep", finish_wait)
    await server._wait_tasks_to_complete()
    if background_task is not None:
        await background_task

    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    value = json.loads(lines[0])
    assert value["logger"] == "uvicorn.error"
    assert value["level"] == "info"
    assert value["message"] == expected_message
    _check_native(value, tmp_path)
    assert project_source_runtime_log_message_v1(
        lines[0], source="workbench", process_name="python",
    ) == {
        "event": "service_lifecycle", "parse_status": "registered", "level": "info",
    }

    for mutated in (
        {**value, "message": expected_message + " private detail"},
        {**value, "detail": "private detail"},
    ):
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            _check_native(mutated, tmp_path)


def test_periodic_maintenance_failure_reaches_native_logs_only_as_safe_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """真实内部失败 emitter 的周期维护诊断经 JSON formatter 后可核验，正文仍失败关闭。"""
    stream = _capture_logger(monkeypatch, DIAGNOSTIC_LOGGER_NAME)
    original_error = StorageBackupIntegrityError("private-backup-content")
    emitted = emit_internal_failure(
        original_error,
        trace_id="trc_" + "a" * 32,
        operation_id="storage.maintenance.periodic",
        context={"failure_stage": "periodic_maintenance"},
    )

    assert emitted is ObservabilityEmitResult.ACCEPTED
    line = stream.getvalue()
    assert "private-backup-content" not in line
    value = json.loads(line)
    assert value["event_name"] == "internal.failure"
    assert value["operation_id"] == "storage.maintenance.periodic"
    assert value["context"] == {"failure_stage": "periodic_maintenance"}
    assert value["exception"]["exception_type"] == (
        "app.infrastructure.storage.errors.StorageBackupIntegrityError"
    )
    assert value["exception"]["message"] == "exception_details_withheld"
    _check_native(value, tmp_path)

    exception = value["exception"]
    context = value["context"]
    rejected = (
        {**value, "body": "private-backup-content"},
        {**value, "context": {**context, "body": "private-backup-content"}},
        {**value, "context": {"failure_stage": "unregistered_stage"}},
        {**value, "exception": {**exception, "message": "private-backup-content"}},
        {**value, "exception": {**exception, "traceback": "private-backup-content"}},
        {**value, "exception": {**exception, "private": "private-backup-content"}},
    )
    for mutated in rejected:
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            _check_native(mutated, tmp_path)

def test_active_sources_failure_reason_is_closed_and_retained(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """活动来源失败只保留闭集原因码，且新诊断仍可通过原生保留日志校验。"""
    stream = _capture_logger(monkeypatch, DIAGNOSTIC_LOGGER_NAME)
    emit_workbench_failure_v1(
        RuntimeError("private-query-detail"),
        trace_id="trc_" + "b" * 32,
        failure=WorkbenchFailureV1.ACTIVE_SOURCES,
        reason_code="access_state_unavailable",
    )
    line = stream.getvalue()
    assert "private-query-detail" not in line
    value = json.loads(line)
    assert value["context"] == {
        "failure_stage": "knowledge_read", "error_code": "access_state_unavailable",
    }
    from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
    assert project_runtime_log_message_v1(line)["reason"] == "access_state_unavailable"
    _check_native(value, tmp_path)
    for reason in (["access_state_unavailable"], {"reason": "access_state_unavailable"}, "acceptable_evidence_bundle"):
        with pytest.raises(ValueError, match="workbench_retained_log_unregistered"):
            _check_native({**value, "context": {"failure_stage": "knowledge_read", "error_code": reason}}, tmp_path)
    emit_workbench_failure_v1(
        RuntimeError("private-query-detail"),
        trace_id="trc_" + "b" * 32,
        failure=WorkbenchFailureV1.ACTIVE_SOURCES,
        reason_code="private-query-detail",
    )
    fallback = json.loads(stream.getvalue().splitlines()[-1])
    assert fallback["context"]["error_code"] == "unexpected_exception"
