"""验证诊断只读取项目日志、有界推进游标，并阻止原始正文进入安全事件与导出。"""

import io
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, Self

import pytest
from pydantic import TypeAdapter

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH,
)
from agent_contracts.observability.diagnostics import ModelGatewayPhase
from agent_contracts.observability.ocr import OcrDiagnosticV1
from agent_contracts.observability.phases import RUNTIME_PHASE_REASONS_V1
from agent_contracts.observability.runtime_logs import (
    RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1,
    RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1,
    RUNTIME_LOG_UNITS_V1,
    RuntimeDiagnosticExportV1,
    RuntimeLogEventV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
    RuntimePersistentComponentV1,
    RuntimeWorkerFailureV1,
    project_runtime_log_message_v1,
    project_source_runtime_log_message_v1,
    runtime_log_source_v1,
)
from agent_contracts.observability.service_logs import project_caddy_metadata_v1
from agent_contracts.release_identity import APPLICATION_VERSION
from deploy.workbench_host import runtime_diagnostics as diagnostics
from knowledge_base.application.control.kbctl_runtime import render_operation_status_v1
from knowledge_base.domain.governance.control import (
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from lyraflock_server.diagnostic_query import json_bytes, match_event, query_identity
from tests.unit.lyraflock_server.installation_support import installation_for

_APPLICATION_ROLES: tuple[Literal["backend", "gateway"], ...] = ("backend", "gateway")
_INSTALLATION = installation_for(Path(__file__).resolve().parent / "diagnostics-fixture")


@pytest.fixture
def managed_knowledge_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """诊断场景使用明确的本地服务归属，不从被测宿主读取服务安装记录。"""
    from deploy.workbench_host import native_installation

    monkeypatch.setattr(native_installation, "persistent_knowledge_units",
                        lambda _: tuple(unit for _, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1))


@pytest.fixture
def registered_diagnostic_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    """根入口取得显式绑定的完整安装对象。"""
    monkeypatch.setattr(diagnostics, "load_bound_installation", lambda _path: _INSTALLATION)


@pytest.fixture
def registered_diagnostic_journals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """日志扫描使用独立目录中的登记 namespace，记录仍经实际投影校验。"""
    monkeypatch.setattr(diagnostics, "_JOURNAL_ROOTS", (tmp_path / "persistent", tmp_path / "runtime"))
    journal = tmp_path / "persistent" / ("a" * 32 + "." +
                                        _INSTALLATION.application_instance_resources.journal_namespace)
    journal.mkdir(parents=True)
    (journal / "system.journal").touch()
    knowledge = tmp_path / "persistent" / ("a" * 32 + "." + _INSTALLATION.knowledge_resources.journal_namespace)
    knowledge.mkdir(exist_ok=True)
    (knowledge / "system.journal~").touch()


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_journal_sources_include_only_registered_namespaces(tmp_path: Path) -> None:
    """持久、运行中和轮转文件统一排序；相近实例、默认 namespace 与非 journal 文件不参与扫描。"""
    app_namespace = _INSTALLATION.application_instance_resources.journal_namespace
    knowledge_namespace = _INSTALLATION.knowledge_resources.journal_namespace
    expected: set[str] = set()
    for root, namespace, filename, selected in (
        ("persistent", app_namespace, "system.journal", True),
        ("persistent", app_namespace, "system@previous.journal", True),
        ("persistent", knowledge_namespace, "system.journal~", True),
        ("runtime", knowledge_namespace, "system.journal", True),
        ("persistent", app_namespace + "-other", "system.journal", False),
        ("persistent", "", "system.journal", False),
        ("persistent", app_namespace, "system.journal.backup", False),
    ):
        directory = tmp_path / root / ("a" * 32 + ("." + namespace if namespace else ""))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.touch()
        if selected:
            expected.add("--file=" + str(path))
    arguments = diagnostics._journal_arguments(installation=_INSTALLATION)  # noqa: SLF001
    assert [item for item in arguments if item.startswith("--file=")] == sorted(expected)
    assert not any(item.startswith("--namespace=") for item in arguments)
    assert _INSTALLATION.application_instance_resources.service("backend")[0] in arguments


def test_missing_registered_journals_report_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """两个登记来源均缺失时明确不可读，不扩大到宿主默认日志，也不返回虚假的空结果。"""
    monkeypatch.setattr(diagnostics, "_JOURNAL_ROOTS", (tmp_path / "missing",))
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert page.state == "unavailable" and page.reason == "journal_unavailable"
    assert not page.events and page.next_cursor is None and page.follow_cursor is None


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_missing_knowledge_namespace_is_not_an_empty_query(tmp_path: Path) -> None:
    """工作台日志仍在时，知识来源缺失必须可定位。"""
    namespace = _INSTALLATION.knowledge_resources.journal_namespace
    (tmp_path / "persistent" / ("a" * 32 + "." + namespace) / "system.journal~").unlink()
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(source="qdrant"))
    assert (page.state, page.reason, page.missing_sources) == ("unavailable", "journal_unavailable", ["knowledge"])


@pytest.mark.usefixtures("registered_diagnostic_installation")
@pytest.mark.usefixtures("managed_knowledge_services")
def test_root_entry_decodes_stdin_and_trusted_installation_bytes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """真实字节来源须在边界解码；不能把解析失败吞成未知组件而仍返回成功。"""
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["read-diagnostics", "overview"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{}")))
    observed_commands: list[list[str]] = []

    def observe_units(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        observed_commands.append(arguments)
        return subprocess.CompletedProcess(
            [],
            0,
            f"Id={_INSTALLATION.application_instance_resources.service('backend')[0]}\nLoadState=loaded\nActiveState=active\nResult=success\n",
            "",
        )

    monkeypatch.setattr(subprocess, "run", observe_units)
    monkeypatch.setattr(diagnostics, "_retained_edge", lambda *_a, **_k: datetime(2026, 9, 22, tzinfo=UTC))
    assert diagnostics.main(installation_file=_INSTALLATION.installation_path) == 0
    value = json.loads(capsys.readouterr().out)
    assert len(value["components"]) == 10
    assert value["components"][0]["service"]["active_state"] == "active"
    assert value["components"][0]["service"]["started_at"] is None
    assert value["components"][1]["service"]["observation"] == "unavailable"
    assert value["knowledge_binding"] == "configured"
    assert value["log_state"] == "available"
    assert observed_commands[0][2:4] == [
        _INSTALLATION.application_instance_resources.service(role)[0] for role in _APPLICATION_ROLES
    ]


@pytest.mark.usefixtures("managed_knowledge_services")
def test_component_observation_fallback_resolves_backend_by_semantic_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemd 观察失败时保留每个已声明组件，不依赖 native service 登记顺序。"""

    def unavailable(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("systemctl unavailable")

    monkeypatch.setattr(subprocess, "run", unavailable)
    monkeypatch.setattr(diagnostics, "_retained_edge", lambda *_a, **_k: None)

    overview = diagnostics.read_overview(_INSTALLATION)

    persistent = [
        component for component in overview.components[:2] if isinstance(component, RuntimePersistentComponentV1)
    ]
    assert [(component.unit, component.service.observation) for component in persistent] == [
        (_INSTALLATION.application_instance_resources.service(role)[0], "unavailable")
        for role in _APPLICATION_ROLES
    ]


@pytest.mark.usefixtures("managed_knowledge_services")
def test_exact_components_preserve_missing_units_timer_and_execution_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定目录与日志模式分开；服务成功、timer 停用和缺失单元各有自己的观察。"""
    maintenance = _INSTALLATION.knowledge_resources.unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "maintenance.service")
    timer = maintenance.removesuffix("service") + "timer"
    operation = _INSTALLATION.knowledge_resources.unit(
        KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "import@0193d344-9a10-7000-8000-000000000001.service"
    )
    commands: list[list[str]] = []

    def run(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        commands.append(arguments)
        assert options["env"] == {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "TZ": "UTC"}
        return subprocess.CompletedProcess(
            [],
            1,
            (
                f"Id={maintenance}\nLoadState=loaded\nActiveState=inactive\nSubState=dead\nType=oneshot\n"
                "RemainAfterExit=no\nResult=success\nExecMainCode=1\nExecMainStatus=0\nMainPID=0\nControlPID=0\nJob=\n"
                "InvocationID=" + "a" * 32 + "\nExecMainStartTimestamp=Fri 2026-10-02 16:30:00 UTC\n"
                "ExecMainExitTimestamp=Fri 2026-10-02 16:30:21 UTC\n\n"
                f"Id={timer}\nLoadState=loaded\nActiveState=inactive\nSubState=dead\nUnitFileState=disabled\n"
                "LastTriggerUSec=Fri 2026-10-02 16:30:00 UTC\nNextElapseUSecRealtime=\n"
                "NextElapseUSecMonotonic=1h 2min\n\n"
                f"Id={_INSTALLATION.application_instance_resources.service('gateway')[0]}\nLoadState=not-found\nActiveState=inactive\n\n"
                f"Id={operation}\nLoadState=loaded\nActiveState=activating\nSubState=start\nType=oneshot\nControlPID=123\n"
            ),
            "",
        )

    monkeypatch.setattr(subprocess, "run", run)
    observed = diagnostics._observe_components(_INSTALLATION, knowledge_configured=True, deadline=time.monotonic() + 5)
    by_unit = {item.unit: item for item in observed}
    assert len(observed) == 11  # 6 固定服务、4 对维护 service/timer、1 个当前操作实例。
    component = by_unit[maintenance]
    assert component.kind == "scheduled_task"
    assert component.service.started_at == datetime(2026, 10, 2, 16, 30, tzinfo=UTC)
    assert component.service.exited_at == datetime(2026, 10, 2, 16, 30, 21, tzinfo=UTC)
    assert component.service.exit_code == 1 and component.service.exit_status == 0
    assert component.timer.enabled_state == "disabled" and component.timer.next_trigger_at is None
    assert component.timer.next_trigger_monotonic == "1h 2min"
    gateway = by_unit[_INSTALLATION.application_instance_resources.service("gateway")[0]]
    assert gateway.kind == "persistent_service" and gateway.service.observation == "missing"
    observed_operation = by_unit[operation]
    assert observed_operation.kind == "operation_task" and observed_operation.service.control_pid == 123
    assert len([unit for unit in commands[0] if unit.endswith((".timer", ".service")) and "*" not in unit]) == 14
    assert "--unit" not in commands[0] and RUNTIME_LOG_UNITS_V1[2] not in commands[0]


def test_gc_defaults_do_not_invent_execution_identity_or_time() -> None:
    """默认 success/0 保持原始观察，零身份和错误时间不证明实际执行。"""
    from agent_contracts.observability.systemd import service_observation_v1

    observed = service_observation_v1(
        "fixed.service",
        {
            "LoadState": "loaded",
            "ActiveState": "failed",
            "Result": "success",
            "ExecMainCode": "0",
            "ExecMainStatus": "0",
            "InvocationID": "0" * 32,
            "ExecMainStartTimestamp": "0",
            "ExecMainExitTimestamp": "Fri 2026-10-32 16:30:00 UTC",
        },
    )
    assert observed.active_state == "failed"
    assert observed.invocation_id is None and observed.started_at is None and observed.exited_at is None


@pytest.mark.parametrize(
    ("calibrated", "runtime_ready", "expected"),
    [
        (True, True, None),
        (True, False, "evaluation_runtime_unavailable"),
        (False, False, "evaluation_calibration_required"),
        (None, False, "evaluation_calibration_unavailable"),
    ],
)
def test_overview_projects_calibration_without_replacing_service_facts(
    monkeypatch: pytest.MonkeyPatch,
    calibrated: bool | None,
    expected: str | None,
    runtime_ready: bool,
) -> None:
    """启用条件跟随实例与命令目录；校准读取错误仅影响对应提示，不伪造执行或修改 timer。"""
    from agent_contracts.observability.runtime_logs import (
        RuntimeScheduledComponentV1,
        RuntimeServiceObservationV1,
        RuntimeTimerObservationV1,
    )
    from knowledge_base.domain.governance.control import InternalDueTaskSetV1

    resources = replace(_INSTALLATION.knowledge_resources, managed_unit_prefix="lyraflock-custom-kb-")
    installation = installation_for(
        Path(__file__).resolve().parent / "calibration-fixture", knowledge_instance_resources=resources.to_json_object()
    )
    unit = resources.unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.EVALUATION.unit_code + ".service")
    component = RuntimeScheduledComponentV1(
        unit,
        RuntimeServiceObservationV1(
            unit,
            "available",
            load_state="loaded",
            active_state="inactive",
            result="success",
            exit_code=0,
            exit_status=0,
        ),
        RuntimeTimerObservationV1(
            unit.replace(".service", ".timer"),
            "available",
            load_state="loaded",
            enabled_state="disabled",
            active_state="inactive",
        ),
        "scheduled_task",
    )
    monkeypatch.setattr(diagnostics, "_observe_components", lambda *_a, **_kw: [component])
    monkeypatch.setattr(diagnostics, "_retained_edge", lambda *_a, **_kw: None)
    reads = []

    def check(installed: dict[str, object]) -> bool:
        reads.append(installed)
        if calibrated is None:
            raise ValueError("invalid calibration record")
        return calibrated

    monkeypatch.setattr(diagnostics, "evaluation_calibration_ready", check)
    runtime_checks: list[dict[str, object]] = []

    def check_runtime(installed: dict[str, object], *, timeout_seconds: float) -> None:
        assert 0 < timeout_seconds <= 5
        runtime_checks.append(installed)
        if not runtime_ready:
            raise ValueError("maintenance_evaluation_runtime_unavailable")

    monkeypatch.setattr(diagnostics, "require_evaluation_runtime_ready", check_runtime)
    observed = diagnostics.read_overview(installation).components[0]
    assert isinstance(observed, RuntimeScheduledComponentV1)
    assert observed.activation_blocker == expected
    assert bool(runtime_checks) is (calibrated is True)
    assert observed.service == component.service and observed.timer == component.timer
    assert observed.service.invocation_id is None and observed.service.started_at is None
    assert reads == [installation.model_dump(mode="json")]


def test_systemd_execution_and_timer_timestamps_preserve_fractional_seconds() -> None:
    """服务起止及实时调度保留来源小数秒，空计划不补成整秒时间。"""
    from agent_contracts.observability.systemd import service_observation_v1, timer_observation_v1

    service = service_observation_v1(
        "fixed.service",
        {
            "LoadState": "loaded",
            "ExecMainStartTimestamp": "Fri 2026-10-09 03:04:05.123001 UTC",
            "ExecMainExitTimestamp": "Fri 2026-10-09 03:04:05.123999 UTC",
        },
    )
    timer = timer_observation_v1(
        "fixed.timer",
        {
            "LoadState": "loaded",
            "LastTriggerUSec": "Fri 2026-10-09 03:04:05.1 UTC",
            "NextElapseUSecRealtime": "Fri 2026-10-09 03:04:06 UTC",
        },
    )
    assert service.started_at == datetime(2026, 10, 9, 3, 4, 5, 123001, tzinfo=UTC)
    assert service.exited_at == datetime(2026, 10, 9, 3, 4, 5, 123999, tzinfo=UTC)
    assert timer.last_trigger_at == datetime(2026, 10, 9, 3, 4, 5, 100000, tzinfo=UTC)
    assert timer.next_trigger_at == datetime(2026, 10, 9, 3, 4, 6, tzinfo=UTC)
    assert timer_observation_v1("fixed.timer", {"LoadState": "loaded"}).next_trigger_at is None


@pytest.mark.usefixtures("registered_diagnostic_installation", "registered_diagnostic_journals")
@pytest.mark.parametrize("action", ["events", "export"])
def test_journal_microseconds_survive_event_and_export_transport(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    """按 OCR 尝试查询和导出安全证据，并保留 journal 收集时刻精度。"""
    fixed_now = datetime(2026, 10, 9, 3, 4, 10, tzinfo=UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            """固定查询窗口，避免测试受执行日期与边界秒变化影响。"""
            selected = fixed_now.astimezone(tz) if tz is not None else fixed_now.replace(tzinfo=None)
            return cls(
                selected.year,
                selected.month,
                selected.day,
                selected.hour,
                selected.minute,
                selected.second,
                selected.microsecond,
                tzinfo=selected.tzinfo,
                fold=selected.fold,
            )

    seconds = int(datetime(2026, 10, 9, 3, 4, 5, tzinfo=UTC).timestamp())
    expected = [datetime(2026, 10, 9, 3, 4, 5, microsecond, tzinfo=UTC) for microsecond in (123999, 123001, 0)]
    trace_id = "fixture-ocr-attempt"
    ocr = OcrDiagnosticV1(phase="validation", reason="ocr_table_structure_invalid", field_path="/blocks/0/table")
    records = [
        {
            "__CURSOR": f"s=clock{index}",
            "__REALTIME_TIMESTAMP": str(seconds * 1_000_000 + instant.microsecond),
            "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench.service", _INSTALLATION),
            "PRIORITY": "3", "_COMM": "python",
            "MESSAGE": json.dumps({
                "timestamp": "2030-01-01T00:00:00Z", "logger": "app.observability.diagnostic", "level": "error",
                "message": "诊断事件", "event_name": "ocr.phase",
                "trace_id": trace_id if index < len(expected) else "other-attempt",
                "operation_id": "ocr.recognize", "status": "failed", "context": ocr.metadata(),
            }),
        }
        for index, instant in enumerate((*expected, expected[-1]))
    ]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(records)

    monkeypatch.setattr(diagnostics, "datetime", FixedDateTime)
    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    monkeypatch.setattr(
        diagnostics,
        "read_overview",
        lambda *_a, **_k: RuntimeOverviewV1(
            fixed_now,
            None,
            None,
            [],
            None,
            "lyraflock-workbench",
            "available",
            expected[-1],
            expected[0],
        ),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["read-diagnostics", action])
    monkeypatch.setattr(
        sys,
        "stdin",
        SimpleNamespace(
            buffer=io.BytesIO(
                json.dumps({
                    "since": "2026-10-09T03:04:04Z", "until": "2026-10-09T03:04:06Z", "trace_id": trace_id,
                }).encode(),
            )
        ),
    )

    assert diagnostics.main(installation_file=_INSTALLATION.installation_path) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "2030-01-01" not in captured.out
    if action == "events":
        page = TypeAdapter(RuntimeLogPageV1).validate_json(captured.out)
    else:
        result = TypeAdapter(RuntimeDiagnosticExportV1).validate_json(captured.out)
        page = result.logs
    assert page.state == "available" and [event.timestamp for event in page.events] == expected
    assert all(event.trace_id == trace_id and event.ocr == ocr for event in page.events)
    encoded = json.loads(captured.out)
    logs = encoded if action == "events" else encoded["logs"]
    assert [event["timestamp"] for event in logs["events"]] == [
        "2026-10-09T03:04:05.123999+00:00",
        "2026-10-09T03:04:05.123001+00:00",
        "2026-10-09T03:04:05+00:00",
    ]


def test_caddy_nonzero_shutdown_preserves_exit_status_as_error() -> None:
    """完整已登记生命周期仍按退出状态解释，非零退出不能被正常摘要吞掉。"""
    value = {"ts": 1, "level": "info", "msg": "shutdown complete", "signal": "SIGTERM", "exit_code": 2}
    event = project_source_runtime_log_message_v1(json.dumps(value), source="https", process_name="caddy")
    assert event["parse_status"] == "registered" and event["level"] == "error" and event["exit_status"] == 2


@pytest.mark.parametrize(("message", "field"), (
    ({"msg": "serving initial configuration"}, "ts"),
    ({"msg": "handled request", "logger": "http.log.access.access", "event_name": "http.edge.request.completed",
      "direction": "edge", "http_method": "GET", "route_class": "workbench", "status": 200,
      "duration": 0.1, "bytes_read": 0, "size": 0}, "duration"),
    *[({"msg": "storage cleaning happened too recently; skipping for now", "logger": "tls",
        "storage": "FileStorage:/data/caddy", "instance": "00000000-0000-0000-0000-000000000001",
        "try_again": 1, "try_again_in": 1}, field) for field in ("try_again", "try_again_in")],
    ({"level": "error", "msg": "dial tcp 127.0.0.1:31922: connect: connection refused",
      "logger": "http.log.error", "duration": 0.1, "err_id": "abcdef", "status": 502}, "duration"),
))
def test_caddy_out_of_range_numbers_raise_registered_validation_error(message: dict[str, object], field: str) -> None:
    """巨整数先按数值范围拒绝，不能在保留日志的调用边界逸出 OverflowError。"""
    value = {"ts": 1, "level": "info", **message}
    project_caddy_metadata_v1(value, upstream="127.0.0.1:31922")
    value[field] = 10**400
    with pytest.raises(ValueError, match="application_gateway_"):
        project_caddy_metadata_v1(value, upstream="127.0.0.1:31922")


@pytest.mark.usefixtures("registered_diagnostic_journals")
@pytest.mark.parametrize(
    ("error", "duration", "duration_ms"),
    (
        ("writing: http2: stream closed", 0.125, 125),
        ("reading: context canceled", 0.0, 0),
        ("writing: write tcp 192.0.2.10:443->192.0.2.20:59123: write: connection reset by peer", 0.12, 120),
        ("writing: write tcp [2001:db8::1]:443->[2001:db8::2]:61234: write: connection reset by peer", 0.01, 10),
    ),
)
def test_caddy_incomplete_response_projects_only_safe_warning_and_is_not_summarized(
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    duration: float,
    duration_ms: int,
) -> None:
    """Caddy 中断警告只产生安全事件，不进入正常服务摘要。"""
    upstream = "127.0.0.1:31922"
    executable = "/opt/tools/caddy-v2.11.4"
    value = {
        "level": "warn",
        "ts": time.time(),
        "logger": "http.handlers.reverse_proxy",
        "msg": "aborting with incomplete response",
        "duration": duration,
        "error": error,
        "upstream": upstream,
    }
    row = {
        **_row(1, message=json.dumps(value)),
        "_SYSTEMD_UNIT": _INSTALLATION.application_instance_resources.service("gateway")[0],
        "_COMM": "caddy-v2.11.4",
        "PRIORITY": "4",
    }

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter([row])

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)

    assert project_caddy_metadata_v1(value, upstream=upstream) == {
        "event": "caddy_upstream_response_incomplete",
        "parse_status": "registered",
        "level": "warning",
        "duration_ms": duration_ms,
    }
    installed = installation_for(
        Path(__file__).resolve().parent / "caddy-fixture",
        listen_port=31922,
        caddy_executable=Path(__file__).resolve().parent / Path(executable).name,
    )
    page = diagnostics.read_events(installed, RuntimeLogQueryV1())

    assert len(page.events) == 1
    event = page.events[0]
    assert (event.source, event.event, event.parse_status, event.level, event.duration_ms) == (
        "https",
        "caddy_upstream_response_incomplete",
        "registered",
        "warning",
        duration_ms,
    )
    assert event.http_status is None and event.upstream_http_status is None
    assert page.service_summaries == []
    assert error not in repr(event) and upstream not in repr(event)


@pytest.mark.parametrize(
    ("changes", "expected_upstream"),
    (
        ({"request": {"uri": "/private?token=secret"}}, "127.0.0.1:31922"),
        ({"error": "writing: unexpected transport failure"}, "127.0.0.1:31922"),
        (
            {"error": "writing: write tcp 192.0.2.999:443->192.0.2.20:9: write: connection reset by peer"},
            "127.0.0.1:31922",
        ),
        (
            {"error": "writing: write tcp 192.0.2.10:65536->192.0.2.20:9: write: connection reset by peer"},
            "127.0.0.1:31922",
        ),
        ({"upstream": "127.0.0.1:31923"}, "127.0.0.1:31922"),
        ({"level": "notice"}, "127.0.0.1:31922"),
    ),
)
def test_caddy_incomplete_response_rejects_unknown_shape_and_upstream(
    changes: dict[str, object],
    expected_upstream: str,
) -> None:
    """额外请求正文、未登记错误、错上游及未知级别都不能成为已登记事件。"""
    value: dict[str, object] = {
        "level": "warn",
        "ts": 1.0,
        "logger": "http.handlers.reverse_proxy",
        "msg": "aborting with incomplete response",
        "duration": 0.125,
        "error": "writing: http2: stream closed",
        "upstream": expected_upstream,
    }
    value.update(changes)

    projected = project_source_runtime_log_message_v1(
        json.dumps(value),
        source="https",
        process_name="caddy",
        caddy_upstream=expected_upstream,
    )

    assert projected.get("event") != "caddy_upstream_response_incomplete"
    assert projected.get("parse_status") != "registered"
    assert "private?token=secret" not in json.dumps(projected)


@pytest.mark.parametrize(
    "duration",
    (
        True,
        math.nan,
        math.inf,
        -0.001,
        (2**53 - 1) / 1000 + 1,
        "0.125",
        None,
    ),
)
def test_caddy_incomplete_response_rejects_invalid_duration(duration: object) -> None:
    """布尔、非有限、负数、越界或非数值 duration 均不进入机器观察。"""
    with pytest.raises(ValueError, match="application_gateway_log_schema_unregistered"):
        project_caddy_metadata_v1(
            {
                "level": "warn",
                "ts": 1.0,
                "logger": "http.handlers.reverse_proxy",
                "msg": "aborting with incomplete response",
                "duration": duration,
                "error": "reading: context canceled",
                "upstream": "127.0.0.1:31922",
            },
            upstream="127.0.0.1:31922",
        )


def test_caddy_incomplete_response_requires_explicit_installed_upstream() -> None:
    """调用方未提供安装上游时，真实 Caddy 响应中断保持未登记。"""
    with pytest.raises(ValueError, match="application_gateway_log_schema_unregistered"):
        project_caddy_metadata_v1(
            {
                "level": "warn",
                "ts": 1.0,
                "logger": "http.handlers.reverse_proxy",
                "msg": "aborting with incomplete response",
                "duration": 0.125,
                "error": "writing: http2: stream closed",
                "upstream": "127.0.0.1:31922",
            }
        )


@pytest.mark.usefixtures("registered_diagnostic_journals")
@pytest.mark.parametrize(
    "executable, process",
    (
        ("/opt/tools/caddy-v2.11.4", "caddy-v2.11.4"),
        ("/opt/tools/caddy-v2.11.4-and-further", "caddy-v2.11.4-a"),
    ),
)
def test_caddy_process_identity_uses_current_installation_before_safe_projection(
    monkeypatch: pytest.MonkeyPatch,
    executable: str,
    process: str,
) -> None:
    """合法重命名的网关复用固定事件投影；错误进程及其他服务不能借用其身份。"""

    message = json.dumps({"ts": 1, "level": "info", "msg": "shutdown complete", "signal": "SIGTERM", "exit_code": 2})
    rows = [
        {
            **_row(1, message=message),
            "_SYSTEMD_UNIT": _INSTALLATION.application_instance_resources.service("gateway")[0],
            "_COMM": process,
        },
        {
            **_row(2, message=message),
            "_SYSTEMD_UNIT": _INSTALLATION.application_instance_resources.service("gateway")[0],
            "_COMM": "unregistered",
        },
        {**_row(3, message=message), "_COMM": process},
    ]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    installed = installation_for(
        Path(__file__).resolve().parent / "caddy-fixture",
        listen_port=31922,
        caddy_executable=Path(__file__).resolve().parent / Path(executable).name,
    )
    events = diagnostics.read_events(installed, RuntimeLogQueryV1()).events
    assert events[0].parse_status == "registered" and events[0].level == "error"
    assert [event.parse_status for event in events[1:]] == ["unregistered", "unregistered"]


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_only_registered_normal_unassociated_service_records_are_summarized(monkeypatch: pytest.MonkeyPatch) -> None:
    """正常生命周期页内计数，未知及实际警告逐条保留，重复页读取不在服务端累加。"""
    message = json.dumps(
        {
            "timestamp": "2026-10-02T00:00:00Z",
            "logger": "uvicorn.error",
            "level": "info",
            "message": "Application startup complete.",
        }
    )
    records = [{**_row(index, message=message), "_COMM": "python"} for index in range(1, 4)]
    records += [{**_row(4, message=message), "_COMM": "python", "PRIORITY": "4"}, _row(5)]

    @contextmanager
    def rows(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(records)

    monkeypatch.setattr(diagnostics, "_journal_rows", rows)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert len(page.service_summaries) == 1 and page.service_summaries[0].count == 3
    assert len(page.events) == 2 and page.events[0].level == "warning" and page.events[1].level == "unknown"
    assert diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1()).service_summaries == page.service_summaries
    assert diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(level="warning")).service_summaries == []


@pytest.mark.parametrize(("payload", "expected_code"), (
    pytest.param(b"{}", RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1, id="source-unavailable"),
    pytest.param(b'{"limit":0}', RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1, id="invalid-query"),
))
def test_root_entry_distinguishes_invalid_query_from_unavailable_installation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: bytes,
    expected_code: int,
) -> None:
    """非法查询不读取安装文件；合法查询遇到安装损坏时明确返回来源不可用。"""

    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["read-diagnostics", "overview"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(payload)))
    installation_reads: list[Path] = []

    def malformed(path: Path) -> object:
        installation_reads.append(path)
        raise ValueError("malformed installation")

    monkeypatch.setattr(diagnostics, "load_bound_installation", malformed)
    assert diagnostics.main(installation_file=_INSTALLATION.installation_path) == expected_code
    source_unavailable = expected_code == RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1
    assert installation_reads == ([_INSTALLATION.installation_path] if source_unavailable else [])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "diagnostics_request_unavailable\n" if source_unavailable else "diagnostics_query_invalid\n"
    )


def test_persistent_log_sources_follow_the_runtime_service_registry() -> None:
    """持久知识服务的日志来源直接来自中央服务角色，不维护第二份服务名目录。"""

    for role, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1:
        assert runtime_log_source_v1(unit) == role


def _row(index: int, *, message: str = "unregistered private text") -> dict[str, str]:
    return {
        "__CURSOR": f"s=cursor{index}",
        "__REALTIME_TIMESTAMP": str(int(datetime.now(UTC).timestamp() * 1000000)),
        "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench.service", _INSTALLATION),
        "PRIORITY": "6",
        "MESSAGE": message,
    }


@pytest.mark.parametrize(
    "message",
    [
        "private password prompt",
        '{"logger": [], "message": "private password"}',
        '{"logger":"unknown","prompt":"private question","password":"private credential"}',
        '{"diagnostic":"runtime_phase","phase":"build","state":"started","prompt":"private question"}',
    ],
)
def test_unknown_log_formats_never_forward_raw_output(message: str) -> None:
    """文本、未知 logger 和带额外业务字段的伪阶段记录均只剩安全分类。"""
    assert project_runtime_log_message_v1(message) == {}


@pytest.mark.parametrize("reason", sorted(RUNTIME_PHASE_REASONS_V1))
def test_runtime_phase_reason_contract_is_shared_with_log_projection(reason: str) -> None:
    """阶段写入器允许的 reason 必须被诊断投影原样识别，不能维护第二份闭集。"""

    event = project_runtime_log_message_v1(
        json.dumps(
            {
                "diagnostic": "runtime_phase",
                "phase": "service",
                "state": "unknown",
                "operation_ref": "0193d344-9a10-7000-8000-000000000001",
                "reason": reason,
            }
        )
    )
    assert event["parse_status"] == "registered"
    assert event["reason"] == reason


def test_workbench_log_projection_preserves_logger_event_ownership() -> None:
    """实时诊断与保留日志共用 logger 边界；follow-up 可识别，跨 logger 伪装不得登记。"""

    operation_ref = "0193d344-9a10-7000-8000-000000000001"
    account_ref = "a" * 64
    followup = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "business_workbench.knowledge",
                "level": "warning",
                "message": f"management_followup_unavailable operation_ref={operation_ref}",
            }
        )
    )
    assert followup == {
        "event": "management_followup_unavailable",
        "parse_status": "registered",
        "level": "warning",
        "operation_ref": operation_ref,
    }

    operation_message = (
        f"workbench_knowledge_operation account_ref={account_ref} operation_ref={operation_ref} "
        "command=knowledge.import state=running"
    )
    login_message = f"workbench_login account_ref={account_ref}"
    assert project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "business_workbench.security",
                "level": "info",
                "message": login_message,
            }
        )
    ) == {"event": "workbench_login", "parse_status": "registered", "level": "info"}
    assert (
        project_runtime_log_message_v1(
            json.dumps(
                {
                    "logger": "business_workbench.security",
                    "message": operation_message,
                }
            )
        )
        == {}
    )
    assert (
        project_runtime_log_message_v1(
            json.dumps(
                {
                    "logger": "business_workbench.knowledge",
                    "message": login_message,
                }
            )
        )
        == {}
    )


def test_schema_worker_journal_accepts_only_bounded_stage_measurements() -> None:
    """仅接受登记的隔离进程阶段、结果和耗时，不携带校验对象或任意错误正文。"""
    message = "schema_worker stage=exit outcome=ok queue_ms=0.03 startup_ms=323.96 validation_ms=1.37 exit_ms=23.47"

    def project(text: str, logger: str = "app.application.tools.schema_worker") -> object:
        return project_runtime_log_message_v1(json.dumps({"logger": logger, "level": "info", "message": text}))

    for outcome in ("ok", "issues", "cancelled", "schema_startup_timeout", "schema_isolation_unavailable"):
        assert project(message.replace("=ok", "=" + outcome)) == {
            "event": "schema_worker", "parse_status": "registered", "level": "info",
        }
    assert not project(message, "business_workbench.security")
    for invalid in (message + " extra", message.replace("ok", "secret"), message.replace("1.37", "1x37"),
                    message.replace("exit ", "missing ")):
        assert not project(invalid)


def test_gateway_accepts_only_registered_upstream_eof() -> None:
    """重启中断只登记已知的网关事件，保留上游绑定和日志字段限制。"""
    row = {"level": "error", "ts": time.time(), "logger": "http.log.error",
           "msg": "EOF", "duration": 0.123, "err_id": "n1s4j6up", "status": 502}
    upstream = "127.0.0.1:31922"
    assert project_caddy_metadata_v1(row, upstream=upstream)["event"] == "caddy_upstream_eof"
    for bad in (dict(row, status=200), dict(row, msg="EOF extra"), dict(row, extra="value")):
        with pytest.raises(ValueError, match="application_gateway_log_schema_unregistered"):
            project_caddy_metadata_v1(bad, upstream=upstream)
    with pytest.raises(ValueError, match="application_gateway_log_schema_unregistered"):
        project_caddy_metadata_v1(row)


def test_upload_cleanup_warning_projects_only_registered_safe_metadata() -> None:
    """上传清理告警可用于诊断；引用、异常类名和附加正文不进入页面投影。"""
    upload_ref = "0193d344-9a10-7000-8000-000000000001"
    receiver_ref = "0193d344-9a10-7000-8000-000000000002"
    message = (
        f"workbench_upload_cleanup_failed upload_ref={upload_ref} receiver_ref={receiver_ref} failure_type=ValueError"
    )
    event = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "business_workbench.uploads",
                "level": "warning",
                "message": message,
            }
        )
    )
    assert event == {"event": "workbench_upload_cleanup_failed", "parse_status": "registered", "level": "warning"}
    for logger, changed in (
        ("business_workbench.knowledge", message),
        ("business_workbench.uploads", message + " private body"),
        ("business_workbench.uploads", message.replace(receiver_ref, "not-a-uuid")),
    ):
        assert project_runtime_log_message_v1(json.dumps({"logger": logger, "message": changed})) == {}


def test_model_diagnostics_ignore_retired_prompt_identity_fields() -> None:
    """模型诊断只投影当前安全状态字段，已退役的提示身份不能进入事件。"""
    event = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "app.observability.diagnostic",
                "event_name": "model.provider.response",
                "timestamp": "2026-09-29T00:00:00Z",
                "message": "诊断事件",
                "level": "info",
                "status": "success",
                "trace_id": "trc_fixture",
                "operation_id": "spn_fixture",
                "context": {
                    "operation_kind": "model.generation",
                    "span_id": "spn_fixture",
                    "prompt_version": "retired_prompt_v1",
                    "prompt_resource": "retired/resource.json",
                    "prompt_digest": "private source text",
                    "material_state": "no_material_context",
                    "knowledge_state": "selected",
                    "model_action": "query",
                },
            }
        )
    )
    assert event["model_action"] == "query"
    assert not {"prompt_version", "prompt_resource", "prompt_digest", "prompt"}.intersection(event)


@pytest.mark.parametrize(("event_name", "phase", "status"), [
    *(("model.gateway.phase", phase, "succeeded") for phase in ModelGatewayPhase),
    *(("task.answer.stream", phase, "running" if phase == "first_publish" else "completed")
      for phase in ("first_publish", "summary", "transport_summary")),
    *(("model.gateway.phase", ModelGatewayPhase.PROVIDER_EXECUTION, status) for status in ("failed", "cancelled")),
])
def test_stream_phase_projection_keeps_duration_and_trace_without_private_history(
    event_name: str,
    phase: str,
    status: str,
) -> None:
    """模型与正文阶段按事件范围投影；终态及安全字段不携带私有历史。"""
    value = {
        "logger": "app.observability.diagnostic",
        "event_name": event_name,
        "timestamp": "2026-10-11T00:00:00Z",
        "message": "诊断事件",
        "level": "info",
        "status": status,
        "trace_id": "trc_" + "a" * 32,
        "operation_id": "minv_" + "b" * 32,
        "context": {"phase": phase, "duration_ms": 42, "model_config_ref": "model_fixture"},
    }
    event = project_runtime_log_message_v1(json.dumps(value))
    assert event["parse_status"] == "registered"
    assert event["phase"] == phase and event["duration_ms"] == 42
    assert event["trace_id"] == value["trace_id"] and event["state"] == status
    assert not {
        "operation_id",
        "operation_ref",
        "model_config_ref",
        "messages",
        "continuation_state",
    }.intersection(event)
    value["event_name"] = "model.provider.response"
    assert "phase" not in project_runtime_log_message_v1(json.dumps(value))


def test_safe_exception_location_excludes_exception_message() -> None:
    location = {
        "diagnostic": "runtime_failure_location",
        "causes": [
            {"exception_type": "ValueError", "module": "build.py", "function": "run", "line": 18},
        ],
    }
    event = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "uvicorn.error",
                "message": "runtime_exception",
                "level": "error",
                "exception": {"message": "private text", "traceback": json.dumps(location)},
            }
        )
    )
    assert event["parse_status"] == "registered"
    assert "private" not in repr(event)
    assert event["locations"][0].line == 18


@pytest.mark.parametrize(
    "traceback",
    [
        "{}",
        "[" * 16384 + "0" + "]" * 16384,
        '{"diagnostic":"private","diagnostic":"runtime_failure_location",'
        '"causes":[{"exception_type":"ValueError","module":"build.py","function":"run","line":18}]}',
    ],
    ids=("empty-location", "deep-location", "duplicate-location-key"),
)
def test_internal_failure_uses_error_level_without_exposing_exception_text(traceback: str) -> None:
    """已捕获的依赖失败应能按错误级别与 Trace 检索，原异常正文仍隐藏。"""
    event = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "app.observability.diagnostic",
                "event_name": "internal.failure",
                "status": "failed",
                "level": "info",
                "trace_id": "trc_" + "a" * 32,
                "context": {"error_code": "SERVICE_NOT_READY"},
                "exception": {"message": "private text", "traceback": traceback},
            }
        )
    )
    assert event["parse_status"] == "registered"
    assert event["level"] == "error"
    assert event["trace_id"] == "trc_" + "a" * 32
    assert "private text" not in repr(event)
    assert "locations" not in event


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_page_cursor_continues_scanned_rows_and_detects_reclaimed_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    supplied = [_row(3), _row(2), _row(1)]

    @contextmanager
    def rows(arguments: list[str], **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        calls.append(arguments)
        yield iter(supplied)

    monkeypatch.setattr(diagnostics, "_journal_rows", rows)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(limit=2))
    assert page.state == "partial" and len(page.events) == 2 and page.scanned_count == 2
    assert page.next_cursor and page.follow_cursor
    assert any(argument.startswith("--file=") for argument in calls[0])
    assert not any(argument.startswith("--namespace=") for argument in calls[0])
    assert "--unit" in calls[0]
    assert _INSTALLATION.application_instance_resources.service("backend")[0] in calls[0]
    assert all(event.event == "unregistered_log" for event in page.events)
    supplied[:] = [_row(2), _row(1)]
    following = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(limit=2, cursor=page.next_cursor))
    assert following.state == "available" and len(following.events) == 1
    assert any(argument == "--cursor=s=cursor2" for argument in calls[1])
    assert not any(argument.startswith("--since=") for argument in calls[1])
    supplied[:] = [_row(3), _row(4)]
    newer = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(cursor=page.follow_cursor, direction="newer"))
    assert newer.state == "available" and len(newer.events) == 1
    assert not any(argument.startswith("--since=") for argument in calls[2])
    assert "--reverse" not in calls[2]
    too_old = _row(0)
    too_old["__REALTIME_TIMESTAMP"] = str(int((page.since - timedelta(microseconds=1)).timestamp() * 1000000))
    supplied[:] = [_row(2), _row(1), too_old]
    bounded = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(cursor=page.next_cursor))
    assert bounded.state == "available" and len(bounded.events) == 1
    supplied[:] = [_row(1)]
    assert diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(cursor=page.next_cursor)).state == "cursor_expired"
    with pytest.raises(ValueError, match="cursor_invalid"):
        diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(cursor=page.next_cursor, level="error"))


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_empty_follow_uses_time_anchor_without_repeating_history(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    @contextmanager
    def rows(arguments: list[str], **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        calls.append(arguments)
        yield iter(())

    monkeypatch.setattr(diagnostics, "_journal_rows", rows)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert page.state == "empty" and page.follow_cursor
    followed = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(cursor=page.follow_cursor, direction="newer"))
    assert followed.state == "empty"
    assert followed.since == page.until
    assert not any(argument.startswith("--cursor=") for argument in calls[1])


def test_routine_privilege_metadata_regex_accepts_only_registered_sudo_shapes() -> None:
    """仅本服务账户及固定助手/UUID 参数的调用审计可略去；失败正文不能误吞。"""

    account = _INSTALLATION.application_instance_resources.service("backend")[1]
    reference = "018f0a12-3456-7abc-8123-456789abcdef"
    valid = (
        account
        + " : PWD=/ ; USER=root ; COMMAND="
        + str(_INSTALLATION.application_instance_resources.host_path(WORKBENCH_OPERATION_HELPER_PATH))
        + " inspect build "
        + reference
    )
    session_open = (
        "pam_unix(sudo:session): session opened for user root(uid=0) "
        f"by (uid={_INSTALLATION.application_instance_resources.backend_uid})"
    )
    assert diagnostics._privilege_pattern(_INSTALLATION).fullmatch(valid)  # noqa: SLF001
    assert diagnostics._privilege_pattern(_INSTALLATION).fullmatch(session_open)  # noqa: SLF001
    for helper, argument in (
        (WORKBENCH_PREVIEW_HELPER_PATH, reference),
        (WORKBENCH_IMPORT_PREPARATION_HELPER_PATH, reference),
        (WORKBENCH_OPERATION_HELPER_PATH, "maintenance"),
        (WORKBENCH_OPERATION_HELPER_PATH, "build " + reference),
    ):
        assert diagnostics._privilege_pattern(_INSTALLATION).fullmatch(  # noqa: SLF001
            account
            + " : PWD=/ ; USER=root ; COMMAND="
            + str(_INSTALLATION.application_instance_resources.host_path(helper))
            + " "
            + argument
        )
    assert (
        diagnostics._privilege_pattern(_INSTALLATION).fullmatch(  # noqa: SLF001
            account + " : PWD=/ ; USER=root ; COMMAND=/bin/sh -c id"
        )
        is None
    )
    assert (
        diagnostics._privilege_pattern(_INSTALLATION).fullmatch(  # noqa: SLF001
            "other_account : PWD=/ ; USER=root ; COMMAND="
            + str(_INSTALLATION.application_instance_resources.host_path(WORKBENCH_PREVIEW_HELPER_PATH))
            + " "
            + reference
        )
        is None
    )
    assert (
        diagnostics._privilege_pattern(_INSTALLATION).fullmatch(  # noqa: SLF001
            account
            + " : PWD=/ ; USER=root ; COMMAND="
            + str(_INSTALLATION.application_instance_resources.host_path(WORKBENCH_PREVIEW_HELPER_PATH))
            + " bad-reference"
        )
        is None
    )
    assert diagnostics._privilege_pattern(_INSTALLATION).fullmatch("sudo: authorization denied") is None  # noqa: SLF001


@pytest.mark.usefixtures("registered_diagnostic_journals")
@pytest.mark.parametrize("priority", ["5", "6", "7"])
def test_read_audit_noise_advances_cursor_without_hiding_unknown_or_failed_sudo(
    monkeypatch: pytest.MonkeyPatch,
    priority: str,
) -> None:
    """跟随读取不显示自身产生的正常 sudo 元数据，身份不符或失败记录仍保留安全分类。"""
    message = (
        _INSTALLATION.application_instance_resources.service("backend")[1]
        + " : PWD=/ ; USER=root ; COMMAND="
        + str(_INSTALLATION.application_instance_resources.host_path(WORKBENCH_DIAGNOSTICS_HELPER_PATH))
        + " events"
    )
    supplied = [
        {
            **_row(1, message=message),
            "_COMM": "sudo",
            "_UID": str(_INSTALLATION.application_instance_resources.backend_uid),
            "PRIORITY": priority,
        }
    ]

    @contextmanager
    def rows(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(supplied)

    monkeypatch.setattr(diagnostics, "_journal_rows", rows)
    first = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert first.state == "empty" and first.scanned_count == 1 and first.follow_cursor
    inspection = message.replace(
        str(_INSTALLATION.application_instance_resources.host_path(WORKBENCH_DIAGNOSTICS_HELPER_PATH)) + " events",
        str(_INSTALLATION.application_instance_resources.host_path(WORKBENCH_OPERATION_HELPER_PATH))
        + " inspect maintenance",
    )
    supplied.append(
        {
            **_row(4, message=inspection),
            "_COMM": "sudo",
            "_UID": str(_INSTALLATION.application_instance_resources.backend_uid),
            "PRIORITY": priority,
        }
    )
    supplied.extend(
        [
            {**_row(2, message=message), "_COMM": "python", "_UID": "0"},
            {**_row(3, message="sudo: authorization denied"), "_COMM": "sudo", "_UID": "0"},
            {**_row(5, message=message), "_COMM": "sudo", "_UID": "0"},
            {
                **_row(6, message=message),
                "_COMM": "sudo",
                "_UID": str(_INSTALLATION.application_instance_resources.backend_uid),
                "PRIORITY": "4",
            },
        ]
    )
    next_page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(cursor=first.follow_cursor, direction="newer"))
    assert len(next_page.events) == 4 and next_page.scanned_count == 5
    assert all(event.parse_status == "unregistered" for event in next_page.events)
    assert next_page.events[-1].level == "warning"


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_collection_budget_preserves_partial_results_and_continuation(monkeypatch: pytest.MonkeyPatch) -> None:
    def partial() -> Iterator[dict[str, str]]:
        yield _row(1)
        raise TimeoutError

    @contextmanager
    def rows(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield partial()

    monkeypatch.setattr(diagnostics, "_journal_rows", rows)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert len(page.events) == 1 and page.next_cursor
    assert page.state == "partial" and page.reason == "collection_budget_reached"


def test_query_time_and_page_limits_are_bounded() -> None:
    with pytest.raises(ValueError):
        RuntimeLogQueryV1(limit=1001)
    with pytest.raises(ValueError):
        RuntimeLogQueryV1(since=datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(since=datetime.now(UTC) - timedelta(days=8)))


def test_source_bound_projection_recognizes_current_http_events_without_cross_source_spoofing() -> None:
    """HTTP 事件消费共享名称；外部服务和任务单元不能伪装工作台结构化事件。"""
    message = json.dumps(
        {
            "logger": "app.observability.diagnostic",
            "event_name": "http.server.request.completed",
            "timestamp": "2026-09-29T00:00:00Z",
            "message": "诊断事件",
            "status": "rejected",
            "trace_id": "trc_fixture",
            "operation_id": "spn_fixture",
            "level": "info",
            "context": {
                "application_version": APPLICATION_VERSION,
                "span_id": "spn_fixture",
                "direction": "server",
                "http_method": "GET",
                "surface_class": "workbench",
                "http_status": 404,
                "request_bytes": 0,
                "request_body_complete": True,
                "response_bytes": 50,
                "response_body_complete": True,
                "response_media": "json",
                "failure_stage": "protocol_contract",
                "error_code": "REQUEST_FIELD_INVALID",
                "duration_ms": 18,
            },
        }
    )
    event = project_source_runtime_log_message_v1(message, source="workbench", process_name="python")
    assert event["event"] == "http.server.request.completed"
    assert event["parse_status"] == "registered" and event["duration_ms"] == 18
    assert (event["level"], event["state"], event["http_status"], event["error_code"]) == (
        "warning",
        "rejected",
        404,
        "REQUEST_FIELD_INVALID",
    )
    assert "hidden" not in repr(event)
    assert project_source_runtime_log_message_v1(message, source="postgres", process_name="docker") == {}
    assert project_source_runtime_log_message_v1(message, source="task", process_name="python") == {}
    unsafe = json.loads(message)
    unsafe["context"]["private"] = "hidden request"
    assert project_source_runtime_log_message_v1(json.dumps(unsafe), source="workbench", process_name="python") == {
        "parse_status": "malformed",
    }
    for field in ("timestamp", "message", "level"):
        incomplete = json.loads(message)
        del incomplete[field]
        assert project_runtime_log_message_v1(json.dumps(incomplete)) == {"parse_status": "malformed"}


@pytest.mark.parametrize("status_code", [500, True, "500", None, 99, 600])
def test_upstream_response_projects_only_valid_http_status_from_its_registered_event(status_code: object) -> None:
    """上游原事件保留真实 HTTP 状态，其他事件及外部服务不能借同名字段伪装它。"""
    value = {
        "logger": "app.observability.diagnostic",
        "event_name": "upstream.http.response",
        "trace_id": "trc_fixture",
        "context": {"status_code": status_code, "duration_ms": 660},
    }
    message = json.dumps(value)
    event = project_source_runtime_log_message_v1(message, source="workbench", process_name="python")
    assert event["parse_status"] == "registered" and event["duration_ms"] == 660
    if type(status_code) is int and 100 <= status_code <= 599:
        assert event["upstream_http_status"] == status_code
    else:
        assert "upstream_http_status" not in event
    assert project_source_runtime_log_message_v1(message, source="postgres", process_name="docker") == {}
    assert project_source_runtime_log_message_v1(message, source="task", process_name="python") == {}
    value["event_name"] = "upstream.http.request"
    assert "upstream_http_status" not in project_runtime_log_message_v1(json.dumps(value))


@pytest.mark.parametrize(
    ("state", "level"), [("started", "info"), ("completed", "info"), ("failed", "error"), ("unknown", "warning")]
)
def test_runtime_phase_semantic_level_matches_state(state: str, level: str) -> None:
    """没有 formatter 级别的阶段记录按真实状态确定语义级别。"""
    value = {"diagnostic": "runtime_phase", "phase": "service", "state": state}
    assert project_runtime_log_message_v1(json.dumps(value))["level"] == level
    # 含 level 的对象不属于阶段原始协议；更高级别由实际 journal priority 合并。


def test_unregistered_message_and_generic_context_do_not_expose_free_text() -> None:
    """未登记消息与诊断中的自由正文不进入运行投影。"""
    bare = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "app.composition.runtime",
                "message": "knowledge_environment_unavailable",
            }
        )
    )
    assert bare == {}
    generic = project_runtime_log_message_v1(
        json.dumps(
            {
                "logger": "app.observability.diagnostic",
                "event_name": "internal.failure",
                "context": {"state": "private body", "status": "private body", "error_code": "private body"},
            }
        )
    )
    assert "state" not in generic and "error_code" not in generic and "private" not in repr(generic)


def test_agent_task_query_joins_explicit_correlation_and_requested_trace_without_worker_alias() -> None:
    """任务引用定位执行，显式 Trace 补齐请求链路；任务引用不能自行充当 Trace。"""
    task, trace = "task_" + "a" * 32, "trc_" + "b" * 32
    query = RuntimeLogQueryV1(agent_task_ref=task, trace_id=trace)
    original = RuntimeLogEventV1("original", datetime.now(UTC), "workbench", "info", trace_id=trace)
    unlinked_task_trace = replace(original, event_id="unlinked_task_trace", trace_id=task)
    correlated = replace(
        original,
        event_id="correlated",
        trace_id="trc_" + "f" * 32,
        agent_task_ref=task,
        round_number=2,
        step_ref="step_" + "c" * 32,
        invocation_ref="minv_" + "d" * 32,
    )
    unrelated = replace(original, event_id="unrelated", trace_id="trc_" + "e" * 32)
    assert [
        event.event_id
        for event in (original, unlinked_task_trace, correlated, unrelated)
        if match_event(event, query)
    ] == ["original", "correlated"]
    worker_query = RuntimeLogQueryV1(task_ref="0193d344-9a10-7000-8000-000000000001")
    assert match_event(correlated, worker_query) is None
    assert query_identity(query) != query_identity(RuntimeLogQueryV1(trace_id=trace))


def test_failure_filter_matches_one_identity_group_and_keeps_complete_batch() -> None:
    """操作与任务分属两子项不能联合命中；命中后整批保留并标记实际子项。"""
    op_a, op_b = "0193d344-9a10-7000-8000-000000000001", "0193d344-9a10-7000-8000-000000000002"
    task_a, task_b = "0193d344-9a10-7000-8000-000000000003", "0193d344-9a10-7000-8000-000000000004"
    event = RuntimeLogEventV1(
        "event",
        datetime.now(UTC),
        "task",
        "error",
        worker_failures=[
            RuntimeWorkerFailureV1(
                op_a, task_a, "kb-qdrant-control-once", "execution", "worker_execution_failed", str(2**64 - 1)
            ),
            RuntimeWorkerFailureV1(op_b, task_b, "kb-qdrant-control-once", "execution", "worker_execution_failed", "1"),
        ],
    )
    assert match_event(event, RuntimeLogQueryV1(operation_ref=op_a, task_ref=task_b)) is None
    matching = match_event(event, RuntimeLogQueryV1(operation_ref=op_a, task_ref=task_a))
    assert matching is not None and len(matching.worker_failures) == 2
    assert [item.matched for item in matching.worker_failures] == [True, False]
    assert asdict(matching)["worker_failures"][0]["attempt_count"] == "18446744073709551615"


@pytest.mark.usefixtures("registered_diagnostic_journals")
@pytest.mark.parametrize("include_overview", [False, True], ids=["events", "export"])
def test_byte_budget_retries_unconsumed_candidate_and_first_partial(
    monkeypatch: pytest.MonkeyPatch,
    include_overview: bool,
) -> None:
    """完整候选超预算不推进游标；首次 partial 无游标仍可在同一位置重新读取。"""
    records = [_row(index) for index in range(1, 30)]
    overview = (
        RuntimeOverviewV1(datetime.now(UTC), None, None, [], None, "lyraflock-workbench", "empty")
        if include_overview
        else None
    )

    @contextmanager
    def supplied(arguments: list[str], **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        cursor = next((arg.removeprefix("--cursor=") for arg in arguments if arg.startswith("--cursor=")), None)
        offset = next((index for index, row in enumerate(records) if row["__CURSOR"] == cursor), 0)
        yield iter(records[offset:])

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    monkeypatch.setattr(diagnostics, "RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1", 500)
    first = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(), overview=overview)
    assert first.state == "partial" and first.reason == "collection_byte_budget_reached"
    assert first.next_cursor is None and first.follow_cursor is None and first.events == []
    monkeypatch.setattr(diagnostics, "RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1", 8000)
    query = RuntimeLogQueryV1()
    received: list[str] = []
    while True:
        page = diagnostics.read_events(_INSTALLATION, query, overview=overview)
        response = page if overview is None else RuntimeDiagnosticExportV1(overview, page)
        assert len(json_bytes(response)) + 1 <= 8000
        received.extend(item.event_id for item in page.events)
        if page.next_cursor is None:
            break
        query = replace(query, cursor=page.next_cursor)
    assert len(received) == len(set(received)) == len(records)


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_malformed_envelope_and_duplicate_keys_do_not_abort_following_records(monkeypatch: pytest.MonkeyPatch) -> None:
    """坏单行保持 malformed，安全的后续记录和原读取状态继续保留。"""
    phase = '{"diagnostic":"runtime_phase","phase":"service","state":"completed"}'
    bad_level = json.dumps(
        {
            "logger": "app.observability.diagnostic",
            "level": [],
            "message": "诊断事件",
            "timestamp": "2026-09-29T00:00:00Z",
            "event_name": "message.execution.started",
            "trace_id": "trc_fixture",
            "operation_id": "spn_fixture",
            "status": "started",
            "context": {"operation_kind": "message.execution", "span_id": "spn_fixture"},
        }
    )
    messages = [bad_level, phase.replace('"state":', '"state":"failed","state":'), phase]
    records = [{**_row(index, message=text), "_COMM": "python"} for index, text in enumerate(messages, 1)]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(records)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert page.state == "available" and page.reason is None
    assert [item.parse_status for item in page.events] == ["malformed", "malformed", "registered"]


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_raw_journal_byte_budget_remains_distinct_from_time_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """原始 journal 字节耗尽保留字节原因，不改成耗时超限或空结果。"""

    def overflow() -> Iterator[dict[str, str]]:
        yield _row(1)
        raise TimeoutError("collection_byte_budget_reached")

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield overflow()

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert page.state == "partial" and page.reason == "collection_byte_budget_reached"
    assert len(page.events) == 1 and page.next_cursor is not None


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_phase_semantics_do_not_lower_verified_journal_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    """阶段语义提高最低级别后，event 装配仍保留原 journal 已核的 error 与 critical。"""
    records = [
        {
            **_row(
                index,
                message=json.dumps(
                    {
                        "diagnostic": "runtime_phase",
                        "phase": "service",
                        "state": state,
                    }
                ),
            ),
            "_COMM": "python",
            "PRIORITY": priority,
        }
        for index, state, priority in ((1, "unknown", "3"), (2, "failed", "2"))
    ]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(records)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    assert [item.level for item in diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1()).events] == [
        "error",
        "critical",
    ]


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_external_level_is_source_bound_and_unrecognized_format_has_unknown_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker 真实 FATAL/ERROR 不受 journald 的 info priority 误导；未知文本不伪称信息。"""
    rows = [
        {
            **_row(1, message="2026-09-29 00:00:00.000 UTC [42] FATAL: hidden credential"),
            "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench-kb-postgres.service", _INSTALLATION),
            "_COMM": "docker",
        },
        {
            **_row(2, message="2026-09-29 00:00:01.000 UTC [42] ERROR: hidden query"),
            "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench-kb-postgres.service", _INSTALLATION),
            "_COMM": "docker",
        },
        {
            **_row(3, message="private unknown text"),
            "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench-kb-postgres.service", _INSTALLATION),
            "_COMM": "docker",
        },
        {
            **_row(4, message=json.dumps({"level": "error", "msg": "private error", "ts": 1.0})),
            "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench-https.service", _INSTALLATION),
            "_COMM": "caddy",
        },
        {
            **_row(
                5,
                message=json.dumps(
                    {
                        "level": "WARN",
                        "target": "text_embeddings_router",
                        "timestamp": "2026-09-29T00:00:00Z",
                        "filename": "secret.rs",
                        "line_number": 1,
                        "message": "private model text",
                    }
                ),
            ),
            "_SYSTEMD_UNIT": diagnostics._physical_unit("lyraflock-workbench-kb-tei.service", _INSTALLATION),
            "_COMM": "docker",
        },
    ]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert [(event.source, event.level, event.parse_status) for event in page.events] == [
        ("postgres", "critical", "unregistered"),
        ("postgres", "error", "unregistered"),
        ("postgres", "unknown", "unregistered"),
        ("https", "error", "unregistered"),
        ("tei", "warning", "unregistered"),
    ]
    assert "private" not in repr(page)
    assert project_source_runtime_log_message_v1("{", source="https", process_name="caddy") == {
        "parse_status": "malformed",
    }
    assert project_source_runtime_log_message_v1("plain process text", source="tei", process_name="docker") == {}


def test_external_level_does_not_classify_unverified_messages() -> None:
    """来源级别仍可观察；未知字段和非法机器关系不能伪称已登记事件。"""

    caddy = {"level": "error", "msg": "private", "ts": 1.0}
    tei = {
        "filename": "private.rs",
        "level": "ERROR",
        "line_number": 1,
        "message": "private",
        "target": "text_embeddings_router",
        "timestamp": "2026-09-29T00:00:00Z",
    }
    assert project_source_runtime_log_message_v1(
        json.dumps({**caddy, "unexpected": True}),
        source="https",
        process_name="caddy",
    ) == {"level": "error"}
    assert project_source_runtime_log_message_v1(
        json.dumps({**caddy, "ts": "invalid"}),
        source="https",
        process_name="caddy",
    ) == {"parse_status": "malformed", "level": "error"}
    assert project_source_runtime_log_message_v1(
        json.dumps({**tei, "unexpected": True}),
        source="tei",
        process_name="docker",
    ) == {"level": "error"}
    assert project_source_runtime_log_message_v1(
        json.dumps({**tei, "line_number": "invalid"}),
        source="tei",
        process_name="docker",
    ) == {"parse_status": "malformed", "level": "error"}


def test_qdrant_and_tei_startup_warnings_remain_visible_without_raw_text() -> None:
    """Qdrant 和 TEI 启动告警保留 warning 级别，投影不包含自由正文。"""

    qdrant = project_source_runtime_log_message_v1(
        "2026-09-29T00:00:00Z WARN qdrant::startup: Failed to create init file indicator: private path",
        source="qdrant",
        process_name="docker",
    )
    tei = project_source_runtime_log_message_v1(
        json.dumps(
            {
                "filename": "router/src/lib.rs",
                "level": "WARN",
                "line_number": 328,
                "message": "Invalid hostname, defaulting to 0.0.0.0 private context",
                "target": "text_embeddings_router",
                "timestamp": "2026-09-29T00:00:00Z",
            }
        ),
        source="tei",
        process_name="docker",
    )
    assert qdrant == tei == {"level": "warning"}
    assert "private" not in repr((qdrant, tei))


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_fixed_qdrant_greeting_and_docker_name_do_not_hide_real_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定启动装饰和容器名回显不占时间线；错误行和异常优先级仍保留。"""

    greeting = [
        r"           _                 _    ",
        r"  __ _  __| |_ __ __ _ _ __ | |_  ",
        r" / _` |/ _` | '__/ _` | '_ \| __| ",
        r"| (_| | (_| | | | (_| | | | | |_  ",
        r" \__, |\__,_|_|  \__,_|_| |_|\__| ",
        r"    |_|                           ",
        "Version: 1.19.0",
        "Access web UI at http://localhost:6333/dashboard",
        "Agentic Skills: https://skills.qdrant.tech/",
    ]
    for message in greeting:
        assert project_source_runtime_log_message_v1(message, source="qdrant", process_name="docker") == {
            "event": "qdrant_greeting",
            "parse_status": "registered",
            "level": "info",
        }
        assert project_source_runtime_log_message_v1(message, source="postgres", process_name="docker") == {}
    assert (
        project_source_runtime_log_message_v1(
            "Version: 1.19.0, build: 74f3e85b",
            source="qdrant",
            process_name="docker",
        )["event"]
        == "qdrant_greeting"
    )
    assert (
        project_source_runtime_log_message_v1(
            "Version: 2.0.1",
            source="qdrant",
            process_name="docker",
        )["event"]
        == "qdrant_greeting"
    )
    assert (
        project_source_runtime_log_message_v1(
            "Version: 1.19.0 private text",
            source="qdrant",
            process_name="docker",
        )
        == {}
    )
    for source, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1:
        typed_source = runtime_log_source_v1(unit)
        assert typed_source == source
        assert project_source_runtime_log_message_v1(
            unit.removesuffix(".service"), source=typed_source, process_name="docker"
        ) == {
            "event": "docker_container_name",
            "parse_status": "registered",
            "level": "info",
        }
    unit = dict(KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1)["qdrant"]
    rows = [
        {
            **_row(index, message=message),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": "docker",
        }
        for index, message in enumerate([*greeting, unit.removesuffix(".service")], 1)
    ]
    rows.extend(
        [
            {
                **_row(11, message="2026-09-29T00:00:00Z ERROR qdrant: private failure"),
                "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
                "_COMM": "docker",
            },
            {
                **_row(12, message=greeting[0]),
                "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
                "_COMM": "docker",
                "PRIORITY": "4",
            },
        ]
    )

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert page.scanned_count == 12
    assert [(event.level, event.parse_status) for event in page.events] == [
        ("error", "unregistered"),
        ("warning", "unregistered"),
    ]
    assert "private failure" not in repr(page)


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_operation_status_stdout_projects_only_bound_safe_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """构建单元的固定状态 JSON 可识别，失败级别保留，但 status_detail 不进入安全事件。"""

    ref, space = "0193d344-9a10-7000-8000-000000000001", "0193d344-9a10-7000-8000-000000000002"
    now = datetime(2026, 9, 29, tzinfo=UTC)
    detail = OperationStatusDetailV1(
        {
            "progress": {
                "phase": "completed",
                "needs_refresh": False,
                "next_action": "none",
                "next_attempt_at": None,
                "reason_code": None,
                "evaluation_run_ref": None,
                "task_types": [],
            }
        }
    )
    status = OperationStatusV1(
        ref,
        space,
        OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        OperationStateV1.FAILED_TERMINAL,
        bytes(32),
        "build_failed",
        now,
        now,
        detail,
        now,
    )
    unit = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "build@" + ref + ".service"
    message = render_operation_status_v1(status).strip()
    rows = [
        {
            **_row(1, message=message),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": "docker",
        }
    ]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert len(page.events) == 1
    event = page.events[0]
    assert (event.event, event.parse_status, event.level, event.operation_ref, event.state, event.reason) == (
        "operation_status",
        "registered",
        "error",
        ref,
        "failed_terminal",
        "build_failed",
    )
    assert "status_detail" not in repr(page) and "result_digest" not in repr(page)
    assert diagnostics._operation_status_projection(
        {**rows[0], "_SYSTEMD_UNIT": diagnostics._physical_unit(unit.replace(ref, space), _INSTALLATION)}
    ) == {
        "parse_status": "malformed",
    }
    unsafe = json.loads(message)
    unsafe["status_detail"]["private"] = "private credential"
    assert diagnostics._operation_status_projection({**rows[0], "MESSAGE": json.dumps(unsafe)}) == {
        "parse_status": "malformed",
    }
    assert "private credential" not in repr(
        diagnostics._operation_status_projection(
            {
                **rows[0],
                "MESSAGE": json.dumps(unsafe),
            }
        )
    )
    running_detail = OperationStatusDetailV1(
        {
            "progress": {
                "phase": "running",
                "needs_refresh": True,
                "next_action": "wait",
                "next_attempt_at": None,
                "reason_code": None,
                "evaluation_run_ref": None,
                "task_types": [],
            }
        }
    )
    running = OperationStatusV1(
        ref,
        space,
        OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        OperationStateV1.RUNNING,
        None,
        None,
        now,
        None,
        running_detail,
        now,
    )
    assert diagnostics._operation_status_projection(
        {
            **rows[0],
            "MESSAGE": render_operation_status_v1(running).strip(),
        }
    ) == {
        "event": "operation_status",
        "parse_status": "registered",
        "level": "info",
        "operation_ref": ref,
        "state": "running",
    }


@pytest.mark.usefixtures("registered_diagnostic_journals")
@pytest.mark.parametrize("comm", ["docker", "kbctl-launch", "python", "(python)"])
def test_maintenance_idle_summary_is_scoped_to_scan_page_and_failure_stays_visible(
    monkeypatch: pytest.MonkeyPatch,
    comm: str,
) -> None:
    """零处理且零失败才按本页汇总；正处理和工作器失败保留独立事件与续页游标。"""
    unit = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "maintenance.service"
    base = {"command": "run-due", "processed_count": 0, "result_digest": "sha256:" + "a" * 64, "worker_failures": []}
    failure = {
        "outbox_ref": "0193d344-9a10-7000-8000-000000000002",
        "operation_ref": "0193d344-9a10-7000-8000-000000000001",
        "task_type": "kb-qdrant-control-once",
        "phase": "execution",
        "failure_code": "worker_execution_failed",
        "attempt_count": 1,
    }
    rows = [
        {
            **_row(index, message=json.dumps(base)),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": comm,
        }
        for index in (1, 2, 3)
    ]
    rows.append(
        {
            **_row(4, message=json.dumps({**base, "processed_count": 2})),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": comm,
        }
    )
    rows.append(
        {
            **_row(5, message=json.dumps({**base, "worker_failures": [failure]})),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": comm,
        }
    )
    rows.append(
        {
            **_row(6, message='{"command":"run-due",'),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": comm,
        }
    )

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(limit=2))
    assert page.scanned_count == 5 and page.next_cursor
    assert [(item.unit_code, item.command, item.count) for item in page.maintenance_summaries] == [
        ("maintenance", "run-due", 3),
    ]
    assert [(item.event, item.level, item.processed_count, item.worker_failure_count) for item in page.events] == [
        ("maintenance_result", "info", 2, 0),
        ("maintenance_result", "error", 0, 1),
    ]
    assert page.events[1].worker_failures[0].failure_code == "worker_execution_failed"
    assert diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(limit=2, level="error")).maintenance_summaries == []
    assert diagnostics._maintenance_projection(rows[5]) == (False, {"parse_status": "malformed"})
    assert diagnostics._maintenance_projection({**rows[0], "_COMM": "unregistered"}) is None
    assert diagnostics._maintenance_projection({**rows[0], "_COMM": []}) is None
    assert diagnostics._maintenance_projection({**rows[0], "_SYSTEMD_UNIT": "unregistered.service"}) is None


@pytest.mark.usefixtures("registered_diagnostic_journals")
@pytest.mark.parametrize("comm", ["docker", "kbctl-launch", "python", "(python)"])
def test_maintenance_zero_result_warning_and_error_remain_events(
    monkeypatch: pytest.MonkeyPatch,
    comm: str,
) -> None:
    """固定空结果若由来源标为异常，不能被正常空转汇总隐藏。"""

    unit = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "maintenance.service"
    message = json.dumps(
        {"command": "run-due", "processed_count": 0, "result_digest": "sha256:" + "c" * 64, "worker_failures": []}
    )
    rows = [
        {
            **_row(index, message=message),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": comm,
            "PRIORITY": priority,
        }
        for index, priority in ((1, "4"), (2, "3"))
    ]

    @contextmanager
    def supplied(*_args: object, **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows)

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    page = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1())
    assert page.maintenance_summaries == []
    assert [(item.event, item.level, item.processed_count) for item in page.events] == [
        ("maintenance_result", "warning", 0),
        ("maintenance_result", "error", 0),
    ]


@pytest.mark.usefixtures("registered_diagnostic_journals")
def test_idle_only_page_advances_follow_cursor_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """连续空转不占事件列表，跟随游标仍推进到已扫描最后一条。"""
    unit = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "maintenance.service"
    message = json.dumps(
        {"command": "run-due", "processed_count": 0, "result_digest": "sha256:" + "b" * 64, "worker_failures": []}
    )
    rows = [
        {
            **_row(index, message=message),
            "_SYSTEMD_UNIT": diagnostics._physical_unit(unit, _INSTALLATION),
            "_COMM": "docker",
        }
        for index in (1, 2, 3)
    ]

    @contextmanager
    def supplied(arguments: list[str], **_kwargs: object) -> Iterator[Iterator[dict[str, str]]]:
        yield iter(rows[-1:] if any(item.startswith("--cursor=") for item in arguments) else reversed(rows))

    monkeypatch.setattr(diagnostics, "_journal_rows", supplied)
    first = diagnostics.read_events(_INSTALLATION, RuntimeLogQueryV1(source="task"))
    assert first.state == "available" and first.events == []
    assert first.scanned_count == 3 and first.maintenance_summaries[0].count == 3
    assert first.follow_cursor is not None
    second = diagnostics.read_events(
        _INSTALLATION,
        RuntimeLogQueryV1(
            source="task",
            cursor=first.follow_cursor,
            direction="newer",
        ),
    )
    assert second.state == "empty" and second.scanned_count == 0
    assert second.events == [] and second.maintenance_summaries == []
    assert second.follow_cursor is not None
