"""工作台 journal 的目标选择、事件来源和脱敏行为。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from deploy import workbench_journal
from deploy.cli_presentation import format_human_log_event
from deploy.control_plane.contracts import CommandRunner, CompletedCommand, DeploymentControlError


def test_workbench_journal_uses_configured_unit_and_observed_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """站点服务名与 journal 名称独立；服务未加载或无专用命名空间时不能误读其他源。"""

    unit = "team-app.service"
    (tmp_path / "pyproject.toml").write_text(f'[tool.lyraflock.operator]\nworkbench-log-unit = "{unit}"\n')
    monkeypatch.setattr(workbench_journal, "REPOSITORY_ROOT", tmp_path)
    runner = Mock(spec=CommandRunner)
    command = ("systemctl", "show", "--property=LoadState,Id,LogNamespace", "--", unit)
    canonical = "team-backend.service"
    runner.run.return_value = CompletedCommand(
        command, 0, f"Id={canonical}\nLogNamespace=team-log\nLoadState=loaded\n", "",
    )
    assert workbench_journal._journal_selection(runner) == (canonical, "team-log")
    runner.run.assert_called_once_with(command, check=False)
    runner.run.return_value = CompletedCommand(command, 0, f"Id={unit}\nLoadState=loaded\nLogNamespace=\n", "")
    with pytest.raises(DeploymentControlError):
        workbench_journal._journal_selection(runner)


def test_workbench_journal_projects_trace_at_journal_time_and_redacts_credentials() -> None:
    """按应用 Trace 筛选；人工与机器输出使用 journal 时间且都只含脱敏后的消息。"""

    trace = "test_trace_journal"
    message = json.dumps({"message": "read", "trace_id": trace, "context": {"password": "private-test-value"}})
    row = {"MESSAGE": message, "__REALTIME_TIMESTAMP": "1000001"}
    assert workbench_journal._journal_event(row, "another_trace") is None
    frontend = {"event_name": "frontend.diagnostic", "operation_id": "flog_" + "0" * 32, "trace_id": trace}
    assert workbench_journal._journal_event({**row, "MESSAGE": json.dumps(frontend)}, trace) is not None
    colliding = {**frontend, "password=synthetic-first": 1, "password=synthetic-second": 2}
    projected = workbench_journal._journal_event({**row, "MESSAGE": json.dumps(colliding)}, None)
    assert "synthetic-" not in json.dumps(projected)
    event = workbench_journal._journal_event(row, trace)
    assert event is not None
    assert event["journal_timestamp"] == "1970-01-01T00:00:01.000001Z"
    assert "private-test-value" not in json.dumps(event)
    human = format_human_log_event(event, display_timezone="Asia/Shanghai")
    assert "工作台" in human and trace in human and "private-test-value" not in human


def test_workbench_upload_phase_is_visible_without_a_message_field() -> None:
    """上传阶段只有结构化字段，人工查看时能辨认阶段、状态和操作引用。"""

    phase = {"diagnostic": "runtime_phase", "phase": "upload_prepare", "state": "started", "operation_ref": "op_sample"}
    row = {"MESSAGE": json.dumps(phase), "__REALTIME_TIMESTAMP": "1000000"}
    event = workbench_journal._journal_event(row, None)
    assert event is not None and event["event"] == phase
    human = format_human_log_event(event, display_timezone="Asia/Shanghai")
    assert all(value in human for value in phase.values())
