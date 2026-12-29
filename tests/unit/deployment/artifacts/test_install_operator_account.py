"""首次安装的操作者账号由知识任务和工作台共用同一身份合同。"""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from agent_contracts.deployment.clamav import CLAMAV_SIGNATURE_MEMBER_NAMES_V1
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    HOST_NOLOGIN_SHELL_PATH,
    HOST_USERADD_EXECUTABLE_PATH,
    KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_OPERATOR_GID_V1,
    KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    RUNTIME_UID,
    managed_nonlogin_account_add_command_v1,
)
from deploy.knowledge_base.install_linux import KnowledgeInstallationError, LinuxKnowledgeInstaller
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

if TYPE_CHECKING:
    from deploy.knowledge_base.install_tasks import KnowledgeTaskAssets


def _account_installer(resources: KnowledgeInstanceResourcesV1 = WORKBENCH_RESOURCES) -> LinuxKnowledgeInstaller:
    """账户测试只注入实例资源，不执行安装器初始化的文件和镜像检查。"""
    installer = object.__new__(LinuxKnowledgeInstaller)
    installer.resources = resources
    return installer


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
@pytest.mark.parametrize("maintenance_has_docker", [False, True])
def test_formal_instance_does_not_grant_workbench_operator_access(
    monkeypatch: pytest.MonkeyPatch, maintenance_has_docker: bool,
) -> None:
    """新产品实例复用既有固定系统主体且不改名；独立操作者不获得 Docker 权限。"""
    from deploy.knowledge_base import install_tasks

    resources = KnowledgeInstanceResourcesV1.create(
        instance_id="production", endpoint_profile="production", source_commit="a" * 40, operator_gid=10102,
    )
    # 旧版与新版同机时，宿主按历史固定名称登记；不能用被测常量伪造已改名宿主。
    groups = {"lyraflock_kb_service": SimpleNamespace(gr_gid=10100),
              resources.operator_group: SimpleNamespace(gr_gid=10102), "docker": SimpleNamespace(gr_gid=999)}

    def read_user(name: str) -> SimpleNamespace:
        assert name == "lyraflock_kb_maintenance"
        return SimpleNamespace(pw_name=name, pw_uid=10034,
                               pw_gid=10100, pw_shell=str(HOST_NOLOGIN_SHELL_PATH))

    monkeypatch.setattr(importlib.import_module("pwd"), "getpwnam", read_user)
    monkeypatch.setattr(importlib.import_module("grp"), "getgrnam", groups.__getitem__)
    monkeypatch.setattr(os, "getgrouplist", lambda _name, gid: [gid, *([999] if maintenance_has_docker else [])])
    monkeypatch.setattr(install_tasks, "run_install_command",
                        lambda *_args: pytest.fail("unexpected host account mutation"))
    installer = _account_installer(resources)
    if maintenance_has_docker:
        with pytest.raises(KnowledgeInstallationError, match="has_docker_access"):
            install_tasks._accounts(installer, None)
    else:
        install_tasks._accounts(installer, None)


def _operator_preflight_assets(operator_account: str) -> KnowledgeTaskAssets:
    """构造仅供账户首检使用的资产，后续路径若被访问应让测试失败。"""
    from deploy.knowledge_base.install_tasks import KnowledgeTaskAssets

    unused = Path("/operator-preflight-must-stop-before-assets")
    return KnowledgeTaskAssets(
        python_runtime_root=unused,
        project_build_context=unused,
        image_verification_root=unused,
        project_oci_root=unused,
        docling_oci_root=unused,
        clamav_signature_files={},
        operator_account=operator_account,
    )


def test_managed_nonlogin_account_command_is_fixed_and_rejects_options() -> None:
    assert managed_nonlogin_account_add_command_v1("lyraflock_workbench") == (
        str(HOST_USERADD_EXECUTABLE_PATH), "--system", "--uid", str(RUNTIME_UID),
        "--user-group", "--no-create-home",
        "--home-dir", "/nonexistent", "--shell", str(HOST_NOLOGIN_SHELL_PATH), "lyraflock_workbench",
    )
    assert "--uid" not in managed_nonlogin_account_add_command_v1("lyraflock_workbench_tls")
    for name in ("--root", "../operator", "équipe", "9operator"):
        with pytest.raises(ValueError, match="managed account name invalid"):
            managed_nonlogin_account_add_command_v1(name)


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
def test_task_assets_reject_non_workbench_account_before_install_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.knowledge_base import install_tasks

    document: dict[str, object] = {
        name: str(tmp_path / name)
        for name in (
            "python_runtime_root", "project_build_context", "image_verification_root",
            "project_oci_root", "docling_oci_root",
        )
    }
    document.update({
        "clamav_signature_files": {name: str(tmp_path / name) for name in CLAMAV_SIGNATURE_MEMBER_NAMES_V1},
        "operator_account": "--root", "query": None,
    })
    input_path = tmp_path / "task-assets.json"
    input_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(KnowledgeInstallationError, match="task_installation_operator_invalid"):
        install_tasks.KnowledgeTaskAssets.read(input_path)

    monkeypatch.setattr(install_tasks, "_preflight_operator_account",
                        lambda: pytest.fail("invalid account reached host preflight"))
    with pytest.raises(KnowledgeInstallationError, match="task_installation_operator_invalid"):
        install_tasks.preflight_task_runtime_assets(
            object.__new__(LinuxKnowledgeInstaller),
            _operator_preflight_assets("--root"),
        )


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
@pytest.mark.parametrize("uid", [11001, 17001])
def test_registered_native_application_identity_drives_operator_group(
    monkeypatch: pytest.MonkeyPatch, uid: int,
) -> None:
    from deploy.application_identity import application_identity
    from deploy.knowledge_base import install_tasks

    name = "lyraflock_d85b40105dd02e4d_app"
    operator = SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=uid,
                               pw_dir="/nonexistent", pw_shell=str(HOST_NOLOGIN_SHELL_PATH))
    maintenance = SimpleNamespace(pw_name=KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
                                  pw_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
                                  pw_gid=KNOWLEDGE_SERVICE_GID_V1, pw_shell=str(HOST_NOLOGIN_SHELL_PATH))
    users = {name: operator, maintenance.pw_name: maintenance}
    groups = {KNOWLEDGE_SERVICE_GROUP_NAME_V1: SimpleNamespace(gr_gid=KNOWLEDGE_SERVICE_GID_V1),
              KNOWLEDGE_OPERATOR_GROUP_NAME_V1: SimpleNamespace(gr_gid=KNOWLEDGE_OPERATOR_GID_V1),
              "docker": SimpleNamespace(gr_gid=999)}
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwnam", users.__getitem__)
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwuid", lambda _uid: operator)
    monkeypatch.setattr(importlib.import_module("grp"), "getgrnam", groups.__getitem__)
    monkeypatch.setattr(os, "getgrouplist", lambda _name, gid: [gid])
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(install_tasks, "run_install_command", lambda *args: commands.append(args))
    assert application_identity(name) == (uid, uid)
    install_tasks._preflight_operator_account(name)
    install_tasks._accounts(_account_installer(), name)
    assert len(commands) == 1
    assert commands[0][-1] == name
    assert commands[0][-2] == KNOWLEDGE_OPERATOR_GROUP_NAME_V1


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
@pytest.mark.parametrize("fault", ["missing", "root", "home", "shell", "uid_owner"])
def test_native_operator_identity_conflicts_fail_before_host_mutation(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    from deploy.knowledge_base import install_tasks

    name = "lyraflock_d85b40105dd02e4d_app"
    operator = SimpleNamespace(pw_name=name, pw_uid=0 if fault == "root" else 11001, pw_gid=11001,
                               pw_dir="/home/app" if fault == "home" else "/nonexistent",
                               pw_shell="/bin/bash" if fault == "shell" else str(HOST_NOLOGIN_SHELL_PATH))
    def user(_name: str) -> SimpleNamespace:
        if fault == "missing":
            raise KeyError(_name)
        return operator
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwnam", user)
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwuid", lambda uid: (
        SimpleNamespace(pw_name="another", pw_uid=uid) if fault == "uid_owner" else operator))
    monkeypatch.setattr(install_tasks, "run_install_command",
                        lambda *_args: pytest.fail("invalid identity mutated host"))
    with pytest.raises(KnowledgeInstallationError, match="task_operator_identity_conflict"):
        install_tasks._preflight_operator_account(name)
    with pytest.raises(KnowledgeInstallationError, match="task_operator_identity_conflict"):
        install_tasks._accounts(_account_installer(), name)


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
def test_workbench_installer_rejects_existing_backend_account_with_wrong_uid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deploy.workbench_host import install_linux as workbench_installer

    monkeypatch.setattr(importlib.import_module("grp"), "getgrnam", lambda name: SimpleNamespace(
        gr_name=name, gr_gid=12001,
    ))
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwnam", lambda name: SimpleNamespace(
        pw_name=name, pw_uid=998, pw_gid=12001, pw_dir="/nonexistent",
        pw_shell=str(HOST_NOLOGIN_SHELL_PATH),
    ))
    with pytest.raises(ValueError, match="workbench_system_account_conflict"):
        workbench_installer._account("lyraflock_workbench", create=False, uid=12001, gid=12001)


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
@pytest.mark.parametrize("fault", [None, "existing", "uid_owner", "gid_owner", "group_gid", "primary_gid", "home"])
def test_planned_application_account_checks_both_free_or_exact_numeric_identities(
    monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    """首装允许未创建的计划身份，但不能把已占用 UID/GID 或错误既有账号当成可安装输入。"""
    from deploy.application_identity import ApplicationAccountPlan, application_identity, preflight_application_identity
    from runtime_control.identity import RuntimeAccountError

    name, uid, gid = "lyraflock_preflight_test_app", 17001, 17002
    user = SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid + int(fault == "primary_gid"),
                           pw_dir="/home/other" if fault == "home" else "/nonexistent",
                           pw_shell=str(HOST_NOLOGIN_SHELL_PATH))
    group = SimpleNamespace(gr_name=name, gr_gid=gid + int(fault == "group_gid"))
    users = {name: user} if fault in {"existing", "primary_gid", "home"} else {}
    groups = {name: group} if users or fault == "group_gid" else {}
    uids = {uid: SimpleNamespace(pw_name="other", pw_uid=uid)} if fault == "uid_owner" else {
        row.pw_uid: row for row in users.values()
    }
    gids = {gid: SimpleNamespace(gr_name="other", gr_gid=gid)} if fault == "gid_owner" else {
        row.gr_gid: row for row in groups.values()
    }
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwnam", users.__getitem__)
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwuid", uids.__getitem__)
    monkeypatch.setattr(importlib.import_module("grp"), "getgrnam", groups.__getitem__)
    monkeypatch.setattr(importlib.import_module("grp"), "getgrgid", gids.__getitem__)
    plan = ApplicationAccountPlan(name, uid, gid)
    if fault not in {None, "existing"}:
        with pytest.raises(RuntimeAccountError):
            preflight_application_identity(name, plan)
    else:
        assert preflight_application_identity(name, plan) == (uid, gid)
        if fault is None:
            with pytest.raises(RuntimeAccountError):
                application_identity(name)
    with pytest.raises(RuntimeAccountError):
        preflight_application_identity("another_account", plan)


@pytest.mark.parametrize("value", [None, {}, {"name": None, "uid": 17001, "gid": 17001},
                                   {"name": "--root", "uid": 17001, "gid": 17001},
                                   {"name": "valid_name", "uid": 0, "gid": 17001},
                                   {"name": "valid_name", "uid": 17001, "gid": True}])
def test_planned_application_account_rejects_invalid_input(value: object) -> None:
    """计划身份不接受默认账号、root、布尔数值或选项形式的名称。"""
    from deploy.application_identity import ApplicationAccountPlan
    from runtime_control.identity import RuntimeAccountError

    with pytest.raises(RuntimeAccountError):
        ApplicationAccountPlan.from_object(value)


@pytest.mark.skipif(sys.platform != "linux", reason="受管宿主账户只在 Linux 安装")
def test_gateway_identity_conflict_prevents_partial_backend_account_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    """网关 UID 已被其他账号占用时，创建入口不得先落地后端用户或组。"""
    from typing import cast

    from app.composition.workbench.installation import WorkbenchInstallation
    from deploy.workbench_host import install_linux

    resources = SimpleNamespace(backend_uid=17001, backend_gid=17001, gateway_uid=17002, gateway_gid=17002,
                                service=lambda role: ("unused-unit", "planned_" + role))
    installation = cast(WorkbenchInstallation, SimpleNamespace(application_instance_resources=resources))
    empty: dict[object, object] = {}
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwnam", empty.__getitem__)
    monkeypatch.setattr(importlib.import_module("pwd"), "getpwuid", {
        17002: SimpleNamespace(pw_name="other_service", pw_uid=17002),
    }.__getitem__)
    monkeypatch.setattr(importlib.import_module("grp"), "getgrnam", empty.__getitem__)
    monkeypatch.setattr(importlib.import_module("grp"), "getgrgid", empty.__getitem__)
    monkeypatch.setattr(install_linux, "_account", lambda *_args, **_kwargs: pytest.fail("partial account creation"))
    with pytest.raises(ValueError, match="workbench_system_account_conflict"):
        install_linux._create_service_accounts(installation)
