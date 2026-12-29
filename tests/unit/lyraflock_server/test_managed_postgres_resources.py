"""验证宿主管理与候选引导只使用显式绑定的工作台资源。"""

from pathlib import Path

import pytest

from deploy.workbench_host import manage_linux
from scripts.common import install_candidate
from scripts.common.candidate_wheel import CandidateWheelError
from tests.unit.lyraflock_server.installation_support import installation_for, installed_host_for


def test_management_requires_explicit_installation_binding() -> None:
    """未绑定安装记录时，内部读取拒绝访问宿主资源。"""
    with pytest.raises(ValueError, match="maintenance_installation_binding_required"):
        manage_linux._installed()


def test_management_commands_only_reference_bound_application_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停入口与只读管理员探测都引用同一已绑定实例，不使用全局服务账号。"""
    installation = installed_host_for(tmp_path)
    application = installation.application_instance_resources
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])

    def command(*args: str, **_kwargs: object) -> str:
        """仅记录参数，不执行宿主命令。"""
        calls.append(args)
        return ""

    monkeypatch.setattr(manage_linux, "_run", command)
    binding = manage_linux._BOUND_INSTALLATION.set(installation)
    try:
        manage_linux._stop_workbench_and_task_writers()
        manage_linux._run_application_entry("admin_readiness", timeout=15, stage="test")
        assert calls[0][2:] == tuple(unit for _role, unit, _user in application.services)
        assert calls[1][2] == application.service("backend")[1]
        assert calls[1][-1] == str(installation.installation_path)
        assert calls[1][4] == str(installation.python_environment_root / "bin/python")
    finally:
        manage_linux._BOUND_INSTALLATION.reset(binding)
    with pytest.raises(ValueError, match="maintenance_installation_binding_required"):
        manage_linux._installed()


def test_bootstrap_requires_explicit_application_resources(tmp_path: Path) -> None:
    """引导边界拒绝无效实例路径，合法输入与完整模型派生相同服务名。"""
    installation = installation_for(tmp_path)
    application = install_candidate._application_resources(installation.model_dump(mode="json"))
    assert (
        install_candidate._application_services({"application": application})
        == installation.application_instance_resources.services
    )
    with pytest.raises(CandidateWheelError, match="candidate_application_resources_required"):
        install_candidate._application_resources({})
    for root in (
        str(tmp_path / "global-runtime"),
        application["runtime_root"] + "/line\nbreak",
        application["runtime_root"] + "/delete\x7f",
    ):
        with pytest.raises(CandidateWheelError, match="candidate_application_resources_invalid"):
            install_candidate._application_resources({
                "application_instance_resources": {**application, "runtime_root": root},
            })
