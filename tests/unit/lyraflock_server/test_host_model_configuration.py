"""原生模型管理只由应用身份读取凭据，保留成功和失败的管理回执。"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.runtime.model_configuration import MODEL_CONFIGURATION_SCHEMA
from deploy.workbench_host import model_configuration
from deploy.workbench_host.runtime_settings import required_layout_environment
from lyraflock_server import model_configuration as runtime_model_configuration
from tests.unit.lyraflock_server.installation_support import installation_for, installed_host_for


def test_native_model_command_rejects_invalid_cursor_before_starting_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """安装入口把无效历史游标作为模型输入错误返回。"""
    from deploy.workbench_host import manage_linux

    installation = installation_for(tmp_path)
    execute = Mock()
    monkeypatch.setattr(manage_linux, "load_bound_installation", lambda _: installation)
    monkeypatch.setattr(model_configuration, "manage_models", execute)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["lyfk", "model", "history", "--model-ref", "qwen", "--before", "0"])

    assert manage_linux.main(installation_file=installation.installation_path) == 1
    output = capsys.readouterr()
    assert not output.err
    assert json.loads(output.out) == {
        "schema": MODEL_CONFIGURATION_SCHEMA, "action": "history",
        "exit_code": 1, "error_code": "model_configuration_invalid",
    }
    execute.assert_not_called()


def test_native_model_management_uses_bound_application_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只替代进程 I/O；实参构造保留实例身份、隔离解释器、环境白名单和业务失败回执。"""
    installation = installed_host_for(tmp_path)
    environment = required_layout_environment(installation)
    monkeypatch.setattr(model_configuration, "read_formal_environment_file", lambda path: environment)
    monkeypatch.setattr(runtime_model_configuration, "load_runtime_settings",
                        Mock(side_effect=AssertionError("root_secret_read")))
    monkeypatch.setenv("UNTRUSTED_CALLER_ENVIRONMENT", "must-not-propagate")
    receipt = {"schema": MODEL_CONFIGURATION_SCHEMA, "action": "update",
               "exit_code": 1, "error_code": "model_configuration_conflict"}
    process = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(receipt), ""))
    monkeypatch.setattr(subprocess, "run", process)
    assert model_configuration.manage_models(installation, "update", "{}") == receipt
    arguments = process.call_args.args[0]
    assert arguments[1:4] == ("-u", installation.application_instance_resources.service("backend")[1], "--")
    assert arguments[4:7] == (str(installation.python_environment_root / "bin/python"), "-IB", "-c")
    assert arguments[-2:] == (str(installation.installation_path), "update")
    options = process.call_args.kwargs
    assert options["input"] == "{}" and options["timeout"] == 30
    assert options["env"].items() >= environment.items()
    assert "UNTRUSTED_CALLER_ENVIRONMENT" not in options["env"]
    with pytest.raises(ValueError, match="workbench_model_configuration_receipt_invalid"):
        model_configuration.manage_models(installation, "show", "{}")


@pytest.mark.parametrize("case", ("root", "other", "missing_environment", "application"))
def test_model_application_entry_requires_bound_identity_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    """只有登记身份和继承的实例环境能访问应用，业务退出码随回执交付。"""
    installation = installation_for(tmp_path)
    expected_uid = installation.application_instance_resources.backend_uid
    uid = {"root": 0, "other": expected_uid + 1}.get(case, expected_uid)
    environment = required_layout_environment(installation)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    if case == "missing_environment":
        monkeypatch.delenv(next(iter(environment)))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: uid, raising=False)
    monkeypatch.setattr(sys, "argv", ["model_configuration", "show"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(model_configuration, "load_bound_installation", lambda path: installation)
    monkeypatch.setattr(model_configuration, "read_formal_environment_file",
                        Mock(side_effect=AssertionError("root_file_read")))
    receipt = {"schema": MODEL_CONFIGURATION_SCHEMA, "action": "show",
               "exit_code": 1, "error_code": "model_configuration_conflict"}
    execute = AsyncMock(return_value=receipt)
    monkeypatch.setattr(runtime_model_configuration, "manage_model_configuration", execute)
    code = model_configuration.main(installation_file=installation.installation_path)
    captured = capsys.readouterr()
    if case == "application":
        assert code == 0 and json.loads(captured.out) == receipt and not captured.err
        execute.assert_awaited_once()
        assert execute.await_args is not None
        assert execute.await_args.args == ("show", installation.data_root, "{}")
        open_bound = execute.await_args.kwargs["open_models"]
        with pytest.raises(ValueError, match="workbench_model_database_binding_invalid"):
            open_bound(SimpleNamespace(conversation_postgres_secret_file=str(tmp_path / "other-instance"),
                                       storage_generation=installation.storage_generation))
    else:
        assert code == 2 and not captured.out
        assert json.loads(captured.err) == {"reason": "workbench_model_configuration_application_failed"}
        execute.assert_not_awaited()
