"""固定后台单元只读取实际执行身份与安全诊断，不裁决业务接续。"""

import json
import subprocess
from collections.abc import Sequence

import pytest

from deploy.workbench_host.operation_observation import inspect_fixed_unit


@pytest.mark.parametrize("shared_maintenance", [False, True])
def test_collected_unit_reads_only_latest_operation_invocation(
    monkeypatch: pytest.MonkeyPatch, shared_maintenance: bool,
) -> None:
    """回收单元只读取最新调用；坏行不阻断后续合法位置，重复字段不能改写失败原因。"""
    unit = ("lyraflock-kb-maintenance.service" if shared_maintenance else
            "lyraflock-kb-import@0195b623-2a7e-7001-8000-000000000001.service")
    invocation = "a" * 32
    position = {"exception_type": "PostgresStatementExecutionError", "module": "connection.py",
                "function": "_raise_sanitized_postgres_error", "line": 18, "sqlstate": "42725"}
    calls: list[tuple[str, ...]] = []

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(command))
        if command[0].endswith("systemctl"):
            output = "ActiveState=inactive\nInvocationID=\nExecMainStartTimestampMonotonic=0\n"
        elif "--output=json" in command:
            assert "_SYSTEMD_UNIT=" + unit in command
            output = json.dumps({"_SYSTEMD_INVOCATION_ID": invocation})
        else:
            assert "_SYSTEMD_INVOCATION_ID=" + invocation in command and "_SYSTEMD_UNIT=" + unit in command
            output = "\n".join([
                "private document body",
                "[" * 20_000 + "]" * 20_000,
                json.dumps({"failure_code": "unsafe_text", "message": "private exception body"}),
                json.dumps({"diagnostic": "runtime_failure_location", "causes": [position]}),
                '{"failure_code":"unregistered","failure_code":"forged_failure"}',
                json.dumps({"diagnostic": "runtime_failure_location", "causes": [{**position, "line": 999}]}).replace(
                    '{"diagnostic":', '{"diagnostic":"unregistered","diagnostic":', 1,
                ),
                json.dumps({"diagnostic": "runtime_failure_location", "causes": [{**position, "message": "secret"}]}),
            ])
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(subprocess, "run", run)
    result = inspect_fixed_unit(unit, shared_maintenance=shared_maintenance, journal_namespace="fixture-workbench")
    assert result.state == "stopped" and result.reason is None and not result.can_resume
    assert result.scope == ("maintenance" if shared_maintenance else "operation")
    assert [item.model_dump(exclude_none=True) for item in result.diagnostics] == [position]
    assert all("--namespace=fixture-workbench" in call for call in calls if call[0].endswith("journalctl"))
    assert len(calls) == 3 and "private" not in result.model_dump_json() and "secret" not in result.model_dump_json()


@pytest.mark.parametrize(("active", "expected"), [("inactive", "unknown"), ("failed", "failed")])
def test_gc_without_execution_evidence_preserves_unknown_or_actual_failure(
    monkeypatch: pytest.MonkeyPatch, active: str, expected: str,
) -> None:
    """零时间及默认 success 不证明未执行；真实 failed 不因历史身份缺失而抹掉。"""
    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert "--output=cat" not in command, "未确认最新调用身份时不能读取另一次日志"
        output = (f"ActiveState={active}\nResult=success\nInvocationID=\nExecMainStartTimestampMonotonic=0\n"
                  if command[0].endswith("systemctl") else _latest_response)
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(subprocess, "run", run)
    for _latest_response in (
        "", '{"_SYSTEMD_INVOCATION_ID":"invalid","_SYSTEMD_INVOCATION_ID":"' + "a" * 32 + '"}',
    ):
        result = inspect_fixed_unit(
            "lyraflock-kb-maintenance.service", shared_maintenance=True, journal_namespace="fixture-workbench",
        )
        assert result.state == expected and not result.diagnostics
