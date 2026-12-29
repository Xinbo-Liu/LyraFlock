"""宿主操作与资料准备入口只执行固定动作，不接受自由命令或路径。"""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.composition.workbench import installation
from business_workbench.operation_contracts import OperationExecution
from deploy.workbench_host import import_preparation, operation_entry, operation_observation
from knowledge_base.domain.governance.control import background_control_units_v1
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.lyraflock_server.installation_support import installation_for


@pytest.fixture
def registered_workbench(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> installation.WorkbenchInstallation:
    """只替身已验证的安装记录；固定动作仍通过真实资源映射选择单元。"""
    bound = installation_for(tmp_path)
    monkeypatch.setattr(installation, "load_bound_installation", lambda _path: bound)
    return bound


@pytest.mark.usefixtures("registered_workbench")
@pytest.mark.parametrize("kind,prefix", [
    ("import", "lyraflock-kb-import@"),
    ("build", "lyraflock-kb-build@"),
    ("evaluation-prepare", "lyraflock-workbench-evaluation-prepare@"),
])
def test_registered_processing_kind_starts_its_exact_unit(
    monkeypatch: pytest.MonkeyPatch, kind: str, prefix: str,
) -> None:
    operation_ref = "0198ffff-ffff-7fff-8fff-ffffffffffff"
    start = Mock()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", kind, operation_ref])
    monkeypatch.setattr(operation_entry, "_start_fixed_unit", start)
    monkeypatch.setattr(operation_entry, "_import_capacity", lambda _: None)
    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 0
    unit = ("lyraflock-test-workbench-evaluation-prepare@" + operation_ref + ".service"
            if kind == "evaluation-prepare" else WORKBENCH_RESOURCES.unit(prefix + operation_ref + ".service"))
    start.assert_called_once_with(unit)


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["/bin/sh"],
        ["import", "../../etc/passwd"],
        ["import", "0198ffff-ffff-7fff-8fff-ffffffffffff", "extra"],
        ["inspect", "arbitrary.service"],
    ],
)
def test_rejects_unregistered_commands_without_starting_any_process(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    """参数校验不依赖安装材料；非法动作与引用不得读取环境或启动服务。"""
    load = Mock(side_effect=FileNotFoundError("installation missing"))
    start = Mock()
    monkeypatch.setattr(installation, "load_bound_installation", load)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", *arguments])
    monkeypatch.setattr(operation_entry, "_start_fixed_unit", start)
    monkeypatch.setattr(operation_entry, "_import_capacity", lambda _: None)
    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 2
    load.assert_not_called()
    start.assert_not_called()


@pytest.mark.parametrize("platform,uid", [("win32", 0), ("linux", 10001)])
def test_wrong_identity_cannot_prepare_or_wake(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    uid: int,
) -> None:
    """平台或调用身份不符时，两个入口必须在读取安装材料前拒绝。"""
    load = Mock(side_effect=AssertionError("identity validation must precede installation I/O"))
    monkeypatch.setattr(installation, "load_bound_installation", load)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os, "geteuid", lambda: uid, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", "0198ffff-ffff-7fff-8fff-ffffffffffff"])
    assert import_preparation.prepare_main(installation_file=Path("/fixture/installation.json")) == 2
    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 2
    load.assert_not_called()


@pytest.mark.usefixtures("registered_workbench")
def test_registered_background_kind_only_starts_its_fixed_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    start = Mock()
    kind = background_control_units_v1()[0].unit_code
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", kind])
    monkeypatch.setattr(operation_entry, "_start_fixed_unit", start)
    monkeypatch.setattr(operation_entry, "_import_capacity", lambda _: None)
    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 0
    start.assert_called_once_with(WORKBENCH_RESOURCES.unit(f"lyraflock-kb-{kind}.service"))


@pytest.mark.parametrize("kind", ["import", "evaluation-prepare", background_control_units_v1()[0].unit_code])
def test_inspection_uses_the_selected_units_journal_namespace(
    monkeypatch: pytest.MonkeyPatch, registered_workbench: installation.WorkbenchInstallation, kind: str,
) -> None:
    """知识操作和后台维护读取知识日志，评估准备读取应用日志；观察不能唤醒单元。"""
    shared = kind == background_control_units_v1()[0].unit_code
    arguments = [kind] if shared else [kind, "0198ffff-ffff-7fff-8fff-ffffffffffff"]
    observe = Mock(return_value=OperationExecution(scope="maintenance" if shared else "operation", state="unknown"))
    start = Mock()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", "inspect", *arguments])
    monkeypatch.setattr(operation_observation, "inspect_fixed_unit", observe)
    monkeypatch.setattr(operation_entry, "_start_fixed_unit", start)

    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 0
    resources = (registered_workbench.application_instance_resources if kind == "evaluation-prepare"
                 else registered_workbench.knowledge_resources)
    assert observe.call_count == 1
    assert observe.call_args.kwargs == {"shared_maintenance": shared, "journal_namespace": resources.journal_namespace}
    start.assert_not_called()


@pytest.mark.usefixtures("registered_workbench")
def test_storage_wait_returns_a_receipt_without_starting_the_unit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from knowledge_base.domain.execution.local_launcher import ImportCapacityUnavailable
    from knowledge_base.domain.execution.storage_capacity import ImportWaitReason

    start = Mock()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", "import", "0198ffff-ffff-7fff-8fff-ffffffffffff"])
    monkeypatch.setattr(operation_entry, "_start_fixed_unit", start)
    reason = ImportCapacityUnavailable(ImportWaitReason.STORAGE.value)
    monkeypatch.setattr(operation_entry, "_import_capacity", Mock(side_effect=reason))
    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 0
    assert capsys.readouterr().out.strip() == ImportWaitReason.STORAGE.value
    start.assert_not_called()


@pytest.mark.usefixtures("registered_workbench")
def test_systemctl_failure_does_not_report_success(monkeypatch: pytest.MonkeyPatch) -> None:
    kind = background_control_units_v1()[0].unit_code
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "argv", ["helper", kind])
    monkeypatch.setattr(
        operation_entry, "_start_fixed_unit", Mock(side_effect=subprocess.TimeoutExpired("systemctl", 30))
    )
    assert operation_entry.wake_main(installation_file=Path("/fixture/installation.json")) == 1
