"""实例管理与原生安装的单入口检查。"""

from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.common import instance_management as management

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("action", ["start", "status", "restart", "stop", "bootstrap-admin", "init"])
def test_help_does_not_touch_host(action: str, capsys: pytest.CaptureFixture[str]) -> None:
    """帮助不需要安装权限，且不会提示选用内部编排标志。"""
    with pytest.raises(SystemExit) as exit_info:
        management.manage_instance(Path.cwd(), [action, "--help"])
    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    assert "./lyfk instance " + action in output
    assert "--defer-finalization" not in output


def test_installation_uses_single_validated_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """初始化不能跳过最终核验，管理命令只接受声明的操作。"""
    call = Mock(return_value=7)
    monkeypatch.setattr(management, "install_candidate", call)
    assert management.manage_instance(Path.cwd(), ["init", "--defer-finalization"]) == 2
    with pytest.raises(SystemExit) as error:
        management.manage_instance(Path.cwd(), ["replace-instance", "--config", "config"])
    assert error.value.code == 2 and not call.called
    assert management.manage_instance(Path.cwd(), ["init", "--config", "config"]) == 7
    call.assert_called_once_with("workbench", Path.cwd(), ["--config", "config"])


def test_admin_disallows_password_and_does_not_echo(monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    """密码交付只能选择私有文件；拒绝输入时不打印参数值。"""
    call = Mock()
    monkeypatch.setattr(management, "management_program", call)
    with pytest.raises(SystemExit) as exit_info:
        management.manage_instance(Path.cwd(), [
            "bootstrap-admin", "--config", "config", "--admin-username", "local", "--admin-department-ref", "dept",
            "--password-file", "local", "--password", "unexpected-private-value",
        ])
    assert exit_info.value.code == 2
    assert not call.called and "unexpected-private-value" not in capsys.readouterr().err
