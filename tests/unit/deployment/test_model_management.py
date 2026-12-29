"""验证模型管理命令的输入校验、宿主传输与实例回执。"""

import json
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.deployment.layout import DeploymentLayout
from agent_contracts.runtime.model_configuration import (
    MODEL_CONFIGURATION_MAX_REQUEST_BYTES,
    MODEL_CONFIGURATION_SCHEMA,
)
from deploy import deploy as deployment_cli
from deploy import model_configuration
from deploy import operator_control as operator
from deploy.control_plane import local_io
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from tests.unit.deployment.support import StaticCommandRunner


def test_model_management_input_failures_stop_before_instance_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """命令区分文件或游标输入错误与实例内部异常。"""
    monkeypatch.setattr(local_io, "validate_control_python_runtime", lambda _root: None)
    execute = Mock(side_effect=ValueError("private_runtime_failure"))
    monkeypatch.setattr(model_configuration, "local_model_configuration", execute)
    configuration = tmp_path / "model-update.json"
    update = ("--model-ref", "qwen", "--runtime-root", str(tmp_path), "--file", str(configuration))
    # 文件本身恰好到达上限，加入命令选择的模型引用后整个请求超限。
    full_file = b'{"x":"' + b"a" * (MODEL_CONFIGURATION_MAX_REQUEST_BYTES - len(b'{"x":""}')) + b'"}'
    invalid_update = {
        "schema": MODEL_CONFIGURATION_SCHEMA, "action": "update",
        "exit_code": 1, "error_code": "model_configuration_invalid",
    }
    assert deployment_cli.main(("model-update", *update)) == 1
    output = capsys.readouterr()
    assert not output.err and json.loads(output.out) == invalid_update

    args = Namespace(model_ref="qwen", file=configuration)
    for content in (b"{private-input", b"\xff", b"{}".ljust(MODEL_CONFIGURATION_MAX_REQUEST_BYTES + 1),
                    full_file, b"[]", b'{"revision":1,"revision":2}', b'{"model_ref":"other"}'):
        configuration.write_bytes(content)
        assert model_configuration.execute_model_command("update", args, execute) == invalid_update

    assert deployment_cli.main(("--operator", "model", "history", "--model-ref", "qwen",
                                "--runtime-root", str(tmp_path), "--before", "0")) == 1
    assert "model_configuration_invalid" in capsys.readouterr().out
    execute.assert_not_called()

    configuration.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path.parent)
    assert deployment_cli.main(("model-update", "--model-ref", "qwen", "--runtime-root", tmp_path.name,
                                "--file", str(configuration))) == 3
    output = capsys.readouterr()
    assert output.out == "" and "UNEXPECTED_CONTROL_FAILURE" in output.err
    assert "private_runtime_failure" not in output.err
    execute.assert_called_once_with(tmp_path, "update", '{"model_ref":"qwen"}')


@pytest.mark.anyio
async def test_instance_rejects_invalid_model_requests_before_loading_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实例在加载配置和数据库前校验收到的动作参数。"""
    from lyraflock_server import model_configuration as runtime

    unavailable = Mock(side_effect=AssertionError("invalid_input_reached_runtime_dependencies"))
    monkeypatch.setattr(runtime, "load_runtime_settings", unavailable)
    monkeypatch.setattr(runtime, "open_instance_model_configuration", unavailable)
    for action, payload in (
        ("prepare", '{"model_ref":"qwen"}'),
        ("list", '{"model_ref":null}'),
        ("restore", '{"model_ref":"qwen","target_revision":0,"expected_revision":1}'),
        ("update", '{"model_ref":"qwen","expected_revision":1}'),
        ("history", '{"model_ref":"qwen","before":true}'),
        ("history", '{"before":2,"before":3}'),
        ("show", '[]'),
        ("show", '{}'),
    ):
        assert await runtime.manage_model_configuration(action, tmp_path, payload) == {
            "schema": MODEL_CONFIGURATION_SCHEMA, "action": action,
            "exit_code": 1, "error_code": "model_configuration_invalid",
        }


@pytest.mark.anyio
async def test_model_management_host_transports_without_application_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主传递查询、历史、恢复与更新请求并拒绝 FIFO，实例校验参数后执行一次对应操作。"""
    from app.application.model_configuration.service import ModelConfigurationInvalid, ModelConfigurationService
    from app.infrastructure.postgres import PostgresCommitOutcomeUnknown, PostgresUnavailableError
    from app.schemas.model_configuration import ModelConfigurationRevision, initial_model_configuration
    from lyraflock_server import model_configuration as runtime
    from tests.settings_test_support import build_test_settings

    initial = initial_model_configuration()
    update = {"expected_revision": 1, "configuration": initial.model_dump(mode="json")}
    configuration = tmp_path / "model-update.json"
    configuration.write_text(json.dumps(update), encoding="utf-8")
    program = """
import json
import os
import sys
from pathlib import Path

root, configuration = map(Path, sys.argv[1:])
sys.path[:0] = [str(root), str(root / 'src')]
from deploy.model_configuration import model_command_payload

options = {
    'show': {}, 'history': {'before': 3}, 'restore': {'revision': 1, 'expected_revision': 2},
    'update': {'file': configuration},
}
if hasattr(os, 'mkfifo'):
    fifo = configuration.with_suffix('.fifo')
    os.mkfifo(fifo)
    try:
        model_command_payload('update', model_ref='qwen', file=fifo)
    except (OSError, ValueError):
        pass
    else:
        raise AssertionError('model update accepted a FIFO')
print(json.dumps({
    action: json.loads(model_command_payload(action, model_ref='qwen', **arguments))
    for action, arguments in options.items()
}))
"""
    completed = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", program, str(ROOT), str(configuration)],
        cwd=tmp_path, check=False, capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert completed.returncode == 0, completed.stderr
    requests = json.loads(completed.stdout)
    assert requests == {
        "show": {"model_ref": "qwen"}, "history": {"model_ref": "qwen", "before": 3},
        "restore": {"model_ref": "qwen", "target_revision": 1, "expected_revision": 2},
        "update": {**update, "model_ref": "qwen"},
    }

    revision = ModelConfigurationRevision.model_validate(
        {
            "model_ref": "qwen",
            "revision": 3,
            "configuration": initial,
            "created_at": "2026-11-07T00:00:00Z",
            "modified_by": "operator_cli",
        }
    )
    service = AsyncMock(spec=ModelConfigurationService)
    service.current.return_value = service.update.return_value = service.restore.return_value = revision
    service.history.return_value = (revision,)
    context = AsyncMock()
    context.__aenter__.return_value = service
    load = Mock(return_value=build_test_settings(
        wb_identity_postgres_secret_file=".local_secrets/identity-postgres.json",
        wb_upload_postgres_secret_file=".local_secrets/upload-postgres.json",
        wb_ocr_postgres_secret_file=".local_secrets/ocr-postgres.json",
    ))
    monkeypatch.setattr(runtime, "load_runtime_settings", load)
    monkeypatch.setattr(runtime, "open_instance_model_configuration", lambda _: context)
    result = revision.model_dump(mode="json")
    for action, request in requests.items():
        assert await runtime.manage_model_configuration(action, tmp_path, json.dumps(request)) == {
            "schema": MODEL_CONFIGURATION_SCHEMA, "action": action, "exit_code": 0,
            "result": [result] if action == "history" else result,
        }
    service.current.assert_awaited_once_with("qwen")
    service.history.assert_awaited_once_with("qwen", before=3)
    service.restore.assert_awaited_once_with("qwen", 1, expected_revision=2, modified_by="operator_cli")
    service.update.assert_awaited_once_with("qwen", initial, expected_revision=1, modified_by="operator_cli")
    for error, exit_code, code in (
        (ModelConfigurationInvalid("generation_capacity_invalid"), 1, "model_configuration_invalid"),
        (PostgresCommitOutcomeUnknown("commit_outcome_unknown"), 2, "model_configuration_outcome_unknown"),
    ):
        service.update.reset_mock()
        service.update.side_effect = error
        assert await runtime.manage_model_configuration("update", tmp_path, json.dumps(requests["update"])) == {
            "schema": MODEL_CONFIGURATION_SCHEMA, "action": "update", "exit_code": exit_code, "error_code": code,
        }
        service.update.assert_awaited_once()
    context.__aenter__.side_effect = PostgresUnavailableError("postgres_pool_start_failed")
    assert await runtime.manage_model_configuration("list", tmp_path) == {
        "schema": MODEL_CONFIGURATION_SCHEMA, "action": "list",
        "exit_code": 2, "error_code": "model_configuration_unavailable",
    }
    context.__aenter__.side_effect = ValueError("postgres_secret_invalid")
    with pytest.raises(ValueError, match="postgres_secret_invalid"):
        await runtime.manage_model_configuration("show", tmp_path, '{"model_ref":"qwen"}')
    context.__aenter__.side_effect = None
    load.side_effect = ValueError("runtime_configuration_unreadable")
    with pytest.raises(ValueError, match="runtime_configuration_unreadable"):
        await runtime.manage_model_configuration("show", tmp_path, '{"model_ref":"qwen"}')


def test_model_container_correlates_receipt_with_action_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """容器回执须匹配请求动作和进程退出状态，提交结果未知时保留原回执。"""
    from deploy.control_plane.contracts import CompletedCommand

    unknown_receipt = {
        "schema": MODEL_CONFIGURATION_SCHEMA, "action": "update",
        "exit_code": 2, "error_code": "model_configuration_outcome_unknown",
    }
    selected = operator.OperatorContext(
        ROOT, tmp_path / "profile.env", {}, DeploymentLayout(tmp_path), tmp_path, tmp_path,
    )
    container = SimpleNamespace(container_id="model-backend", public_runtime={"running": True})
    monkeypatch.setattr(operator, "_require_active_release_unchanged", lambda _: None)
    monkeypatch.setattr(operator, "_resolve_container", lambda *_: container)
    monkeypatch.setattr(model_configuration, "authorized_python_module_args",
                        lambda *_: ("-m", "scripts.operations.runtime.model_configuration"))
    runner = StaticCommandRunner({}, fallback=CompletedCommand((), 2, json.dumps(unknown_receipt), ""))
    assert model_configuration.managed_model_configuration(selected, "update", "{}", runner=runner) == unknown_receipt
    assert len(runner.commands) == 1
    for override, returncode in (
        ({"exit_code": True}, 1), ({"exit_code": False}, 0),
        ({"schema": "other"}, 2), ({"action": "show"}, 2), ({"exit_code": 1}, 2),
    ):
        runner = StaticCommandRunner({}, fallback=CompletedCommand(
            (), returncode, json.dumps({**unknown_receipt, **override}), "",
        ))
        with pytest.raises(ValueError, match="模型管理回执无效"):
            model_configuration.managed_model_configuration(selected, "update", "{}", runner=runner)
        assert len(runner.commands) == 1
