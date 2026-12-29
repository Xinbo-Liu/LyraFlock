"""工作台管理只消费已绑定安装的配置与存储身份，不能借管理动作修改其他实例。"""

from pathlib import Path

import pytest

from agent_contracts.deployment.configuration import runtime_config_environment_name
from agent_contracts.plugins.management import PluginControlAction, PluginControlRequestAction
from agent_contracts.plugins.paths import plugin_control_root, plugin_instance_id
from app.schemas.plugin_configuration import PluginConfigurationUpdate, PluginProbeDraft
from deploy.workbench_host import plugin_management
from deploy.workbench_host.runtime_settings import required_layout_environment
from tests.plugin_test_support import configuration_store
from tests.unit.lyraflock_server.installation_support import installation_for

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")


@pytest.mark.parametrize(("path_kind", "action"), [
    ("absolute", "enable"), ("relative", "enable"), ("absolute_dot_segments", "enable"),
    ("relative", "validate-draft"), ("relative", "probe"),
])
def test_workbench_plugin_management_uses_installed_identity_and_shared_configuration_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_kind: str, action: PluginControlAction,
) -> None:
    """实例绑定采用安装代次及部署路径；控制回执保留调用方指定的原操作 ID。"""
    installation = installation_for(tmp_path)
    directory = tmp_path if path_kind == "absolute" else installation.data_root / "config"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = configuration_store(directory)
    configuration = str(store.path)
    if path_kind == "relative":
        configuration = str(store.path.relative_to(installation.data_root))
    elif path_kind == "absolute_dot_segments":
        configuration = str(directory / ".." / directory.name / store.path.name)
    environment = {**required_layout_environment(installation),
        runtime_config_environment_name("plugin_configuration_file"): configuration}
    monkeypatch.setattr(plugin_management, "read_formal_environment_file", lambda path: environment)
    requests: list[tuple[str, dict[str, str | None]]] = []
    update: PluginConfigurationUpdate | PluginProbeDraft | None = (
        None if action == "enable" else PluginConfigurationUpdate.model_validate({
        "expected_revision": 7, "configuration": {"kind": "mcp", "admission_profile_ref": "research",
            "connection": {"endpoint": "https://mcp.example.com/mcp", "auth_profile": "reader"},
            "tools": [{"remote_name": "lookup", "authorization_ref": "sample.read"}]}}))
    operation_id = None if action == "validate-draft" else "wb_" + action
    if action == "probe":
        update = PluginProbeDraft.model_validate({"expected_revision": 7, "configuration": {
            "connection": {"endpoint": "https://mcp.example.com/mcp", "auth_profile": "reader"}}})

    class Client:
        """仅隔离真实 socket；宿主绑定、配置变更和公共回执流程保持真实实现。"""

        def __init__(self, root: Path, identity: str, configuration: Path) -> None:
            assert root == plugin_control_root(installation.data_root)
            assert identity == plugin_instance_id(root, installation.storage_generation, store.path)
            assert configuration == store.path

        async def request(self, action: PluginControlRequestAction, *, plugin_id: str | None = None,
                          operation_id: str | None = None, expected_revision: str | None = None,
                          configuration: PluginConfigurationUpdate | PluginProbeDraft | None = None) -> object:
            values = {"plugin_id": plugin_id, "operation_id": operation_id, "expected_revision": expected_revision}
            requests.append((action, values))
            if action in {"validate-draft", "probe"}:
                assert configuration == update
                assert expected_revision is None
                return {"valid": True} if action == "validate-draft" else {
                    "state": "completed", "operation_id": operation_id}
            if action == "list":
                return [{"desired_revision": "a" * 64}]
            if action == "operation":
                from agent_contracts.plugins.management import PluginControlError
                raise PluginControlError("plugin_operation_unknown")
            assert action == "enable" and configuration is None
            assert values["expected_revision"] == "a" * 64
            return {"state": "completed", "operation_id": values["operation_id"]}

    monkeypatch.setattr(plugin_management, "PluginControlClient", Client)
    result = plugin_management.manage_plugins(installation, action, plugin_id="sample", operation_id=operation_id,
        configuration_json=None if update is None else update.model_dump_json())
    assert result["exit_code"] == 0 and result["operation_id"] == operation_id
    assert [name for name, _ in requests] == (["operation", "list", "enable"] if action == "enable" else [action])
    assert requests[-1][1]["plugin_id"] == "sample"


@pytest.mark.parametrize(("invalid_binding", "expected_error"), [
    ("other_generation", "与安装目录不一致"),
    ("relative_escape", "相对路径不得逃逸 application_root"),
])
def test_workbench_plugin_management_rejects_invalid_binding_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid_binding: str, expected_error: str,
) -> None:
    """安装代次不一致或相对配置逃逸应用根时，不能探测 socket 或更新文件。"""
    installation = installation_for(tmp_path)
    environment = {**required_layout_environment(installation),
        runtime_config_environment_name("plugin_configuration_file"): str(installation.data_root / "plugins.json")}
    if invalid_binding == "other_generation":
        environment[runtime_config_environment_name("storage_generation")] = "another_generation"
    else:
        environment[runtime_config_environment_name("plugin_configuration_file")] = "../plugins.json"
    monkeypatch.setattr(plugin_management, "read_formal_environment_file", lambda path: environment)
    with pytest.raises(ValueError, match=expected_error):
        plugin_management.manage_plugins(installation, "list")


@pytest.mark.parametrize("output_available", (True, False))
def test_workbench_plugin_transition_uses_registered_identity_and_migrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], output_available: bool,
) -> None:
    """固定安装记录决定 PG 配置根和数据根；目标部署声明交给已登记的 migrator，回执缺失明确报错。"""
    import json
    import os
    import sys
    from collections.abc import Mapping, Sequence
    from types import SimpleNamespace

    from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA
    from app.composition.workbench.application_resources import workbench_host_environment
    from deploy import application_postgres
    from deploy.application_postgres import ApplicationPostgresBinding, application_postgres_binding_path
    from deploy.bounded_subprocess import RegisteredPythonExecutable
    from deploy.control_plane.contracts import CompletedCommand
    from deploy.control_plane.local_io import SubprocessCommandRunner, isolated_host_python_environment
    from deploy.workbench_host import manage_linux
    from scripts.common.repository_layout import REPOSITORY_ROOT
    from scripts.operations.plugin_transition import build_parser

    installation = installation_for(tmp_path, repository_root=REPOSITORY_ROOT)
    resources, secrets = installation.application_instance_resources, installation.application_postgres_secrets
    binding = ApplicationPostgresBinding(
        path=application_postgres_binding_path(resources.config_root), digest="a" * 64,
        instance_id=resources.instance_id, database_id=secrets.database_id,
        storage_generation=installation.storage_generation, python_executable=tmp_path / "migrator" / "python",
            code_root=tmp_path / "original_installation", generation_binding=resources.config_root / "generation.json",
            backup_binding=None,
        profiles={name: getattr(secrets, name) for name in type(secrets).model_fields if name != "database_id"},
        pgdata=resources.postgres_data_root, pgdata_device=resources.postgres_data_device,
        pgdata_inode=resources.postgres_data_inode, state_root=installation.data_root,
        postgres_image="postgres-fixture", postgres_port=resources.database_admin_port,
        postgres_bind_address="127.0.0.1", container_name="postgres-fixture",
        cluster_password_file=resources.config_root / "cluster-password",
        application_maintenance_binding=None, application_maintenance_helper=None,
        application_maintenance_binding_sha256=None, application_maintenance_helper_sha256=None,
        deployment_kind="workbench", runtime_uid=resources.backend_uid, runtime_gid=resources.backend_gid,
        upload_root=installation.data_root / "uploads",
    )
    environment = {**required_layout_environment(installation),
        runtime_config_environment_name("plugin_configuration_file"): "config/plugins.json"}
    target = tmp_path / "proposed deployment.json"
    operation_id = "-register_research_1"
    receipt = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": "register", "operation_id": operation_id,
               "preview": True, "exit_code": 2, "error_code": "plugin_transition_failed_closed"}
    loaded: list[Path] = []
    validated: list[ApplicationPostgresBinding] = []
    executed: list[tuple[str, ...]] = []

    def load_binding(path: Path, *, expected_deployment_kind: str,
                     require_host_execution: bool) -> ApplicationPostgresBinding:
        assert path == binding.path and expected_deployment_kind == "workbench" and not require_host_execution
        loaded.append(path)
        return binding

    def read_environment(path: Path) -> dict[str, str]:
        assert path == installation.formal_environment_file
        return environment

    def run(runner: SubprocessCommandRunner, arguments: Sequence[str], *, check: bool,
            env: Mapping[str, str] | None = None) -> CompletedCommand:
        assert runner.control_environment == workbench_host_environment()
        assert env == isolated_host_python_environment() and check is False
        assert isinstance(arguments[0], RegisteredPythonExecutable)
        assert tuple(arguments[:4]) == (str(binding.python_executable), "-I", "-B", "-c")
        assert str(installation.repository_root) in json.loads(arguments[5])
        module_index = arguments.index("scripts.operations.plugin_transition")
        child = build_parser().parse_args(arguments[module_index + 1:])
        assert (child.binding, child.runtime_root) == (binding.generation_binding, installation.data_root)
        assert child.deployment_file == installation.data_root / "config/plugins.json"
        assert (child.action, child.plugin_id, child.operation_id) == ("register", "research", operation_id)
        assert child.expected_revision == 0 and child.expected_deployment_sha256 == "b" * 64
        assert (child.target_deployment_file, child.preview) == (target, True)
        executed.append(tuple(arguments))
        return CompletedCommand(tuple(arguments), 2, json.dumps(receipt) if output_available else "", "")

    # 隔离受管文件读取、权限探测与真实进程；安装模型、身份比较和命令构造继续走生产实现。
    monkeypatch.setattr(application_postgres, "load_application_postgres_binding", load_binding)
    monkeypatch.setattr(application_postgres, "_validate_generation_binding", validated.append)
    monkeypatch.setattr(application_postgres, "_validate_host_resource",
                        lambda name, value: None if (name, value) == ("code_root", str(installation.repository_root))
                        else pytest.fail("插件维护没有使用当前工作台安装根"))
    monkeypatch.setattr(plugin_management, "read_formal_environment_file", read_environment)
    monkeypatch.setattr(SubprocessCommandRunner, "run", run)
    monkeypatch.setattr(manage_linux, "load_bound_installation", lambda path: installation)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    arguments = ["workbench-manage", "plugins", "register", "research",
        f"--operation-id={operation_id}", "--expected-revision", "0",
        "--expected-deployment-sha256", "b" * 64, "--deployment-file", str(target),
        "--preview"]
    # 只模拟 CLI 的宿主选择，文件稳定读取仍使用当前平台的真实语义。
    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr(manage_linux, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    assert manage_linux.main(installation_file=installation.installation_path) == 2
    expected = receipt if output_available else {**receipt, "error_code": "plugin_transition_result_unavailable"}
    assert json.loads(capsys.readouterr().out) == expected
    assert loaded == [binding.path] and validated == [binding] and len(executed) == 1
