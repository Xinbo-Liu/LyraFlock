"""管理 CLI 验证宿主 CAS、幂等回执与绑定命令名，不依赖真实 Docker 或后台服务。"""

import argparse
import asyncio
import base64
import io
import json
import os
import shlex
import stat
import sys
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.deployment.container import OPERATOR_ENTRY_ARGUMENT
from agent_contracts.plugins.management import (
    PLUGIN_ACTIONS,
    PLUGIN_MANAGEMENT_SCHEMA,
    PluginControlAction,
    PluginControlError,
    PluginControlRequestAction,
    parse_plugin_control_action,
    parse_plugin_control_request_action,
)
from app.infrastructure.plugins.configuration import atomic_private_json
from app.infrastructure.plugins.control import PluginControlClient
from app.schemas.plugin_configuration import PluginConfigurationUpdate, PluginProbeDraft
from deploy import application_postgres, cli_handlers
from deploy.application_postgres import ApplicationPostgresBinding
from deploy.cli_commands import parse_cli_arguments
from deploy.cli_contract import CliDocumentResult, CliExecutionContext
from deploy.cli_presentation import render_human_document
from deploy.control_plane.contracts import CompletedCommand, DeploymentControlError, Diagnostic
from deploy.instance_entry import host_entry_path
from deploy.plugin_management import (
    local_plugins,
    perform_plugin_action,
    plugin_configuration_payload,
    query_plugin_container,
    runtime_document,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations import plugin_transition
from scripts.operations.runtime import plugin_management as runtime_plugin_management
from scripts.operations.runtime.plugin_management import bound_plugin_client, query_plugin_client
from tests.plugin_test_support import configuration_store
from tests.settings_test_support import build_test_runtime_environment

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")


@pytest.mark.parametrize("operator", (False, True))
def test_bound_plugin_client_resolves_configuration_from_selected_application_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operator: bool,
) -> None:
    """公开入口规范化含点段的相对运行根，相对与绝对配置随后绑定同一实例。"""
    environment = build_test_runtime_environment(
        LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE="config/plugins.json",
        LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE=".local_secrets/core-postgres.json",
        LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE=".local_secrets/identity-postgres.json",
        LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE=".local_secrets/upload-postgres.json",
        LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE=".local_secrets/ocr-postgres.json",
    )
    monkeypatch.setattr("app.settings.loader.process_environment", environment)
    monkeypatch.chdir(tmp_path.parent)
    command = (OPERATOR_ENTRY_ARGUMENT, "plugins", "list") if operator else ("plugins-list",)
    parsed = parse_cli_arguments((*command, "--runtime-root", str(Path(tmp_path.name, "..", tmp_path.name))))
    relative = bound_plugin_client(parsed.runtime_root)
    assert relative.configuration_path == tmp_path / "config" / "plugins.json"
    environment["LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE"] = str(relative.configuration_path)
    absolute = bound_plugin_client(tmp_path)
    assert absolute.instance_id == relative.instance_id
    assert absolute.runtime_root == relative.runtime_root


def test_invalid_plugin_candidate_has_the_same_receipt_at_each_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """缺失文件或无效候选修订在提交前返回原操作的输入失败。"""
    from deploy.workbench_host import manage_linux
    from deploy.workbench_host import plugin_management as host
    from tests.unit.lyraflock_server.installation_support import installation_for

    action: PluginControlAction = "configure"
    identity = "config_sample"
    candidate = '{"expected_revision":0,"configuration":{"kind":"activation","enabled":true}}'
    expected = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": identity,
                "exit_code": 1, "error_code": "plugin_configuration_invalid"}
    bind = Mock(side_effect=AssertionError("invalid input reached the instance"))
    monkeypatch.setattr(runtime_plugin_management, "bound_plugin_client", bind)
    monkeypatch.setattr(host, "bound_plugin_client", bind)
    assert local_plugins(tmp_path, action, plugin_id="sample", operation_id=identity,
                         configuration_json=candidate) == expected
    encoded = base64.b64encode(candidate.encode()).decode()
    monkeypatch.setattr(sys, "argv", ["plugins", action, "--runtime-root", str(tmp_path), "--plugin-id", "sample",
                                     "--operation-id", identity, "--configuration", encoded])
    assert runtime_plugin_management.main() == 1
    assert json.loads(capsys.readouterr().out) == expected

    installation = installation_for(tmp_path)
    file = tmp_path / "candidate.json"
    monkeypatch.setattr(manage_linux, "load_bound_installation", lambda _: installation)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["workbench-manage", "plugins", action, "sample", "--operation-id", identity,
                                     "--configuration-file", str(file)])
    for content in (None, candidate):
        if content is not None:
            file.write_text(content, encoding="utf-8")
        assert manage_linux.main(installation_file=installation.installation_path) == 1
        output = capsys.readouterr()
        assert not output.err and json.loads(output.out) == expected
    bind.assert_not_called()


def test_plugin_action_parsers_preserve_public_and_internal_boundaries() -> None:
    """人工命令不得执行内部目录动作；未知文本和非文本不能因参数来源受信而跳过检查。"""
    for action in PLUGIN_ACTIONS:
        assert parse_plugin_control_action(action) == parse_plugin_control_request_action(action) == action
    assert parse_plugin_control_request_action("catalog") == "catalog"
    with pytest.raises(ValueError, match="plugin_control_action_invalid"):
        parse_plugin_control_action("catalog")
    invalid_values: tuple[object, ...] = (None, 1, [], "unknown")
    for value in invalid_values:
        with pytest.raises(ValueError, match="plugin_control_action_invalid"):
            parse_plugin_control_action(value)
        with pytest.raises(ValueError, match="plugin_control_request_action_invalid"):
            parse_plugin_control_request_action(value)


@pytest.mark.skipif(sys.platform != "linux", reason="正式控制端点依赖 Linux SO_PEERCRED")
def test_local_plugin_action_rejects_rebinding_before_configuration_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取得配置后实例绑定发生变化时，原请求拒绝继续，不能写旧配置后改向新实例提交。"""
    control_root = tmp_path / "control"
    control_root.mkdir(mode=0o700)
    original_root, replacement_root = tmp_path / "original", tmp_path / "replacement"
    original_root.mkdir(mode=0o700)
    replacement_root.mkdir(mode=0o700)
    original_store, replacement_store = configuration_store(original_root), configuration_store(replacement_root)
    original_configuration = original_store.get("sample")
    replacement_configuration = replacement_store.get("sample")
    active_clients: list[PluginControlClient] = []

    def publish_binding(client: PluginControlClient) -> None:
        """模拟服务换绑，元数据仍经过真实私密文件和实例身份校验。"""
        atomic_private_json(control_root / "plugins-control.json", {
            "schema": 1, "instance_id": client.instance_id,
            "configuration_path": str(client.configuration_path), "owner_uid": control_root.stat().st_uid,
        })

    class Client(PluginControlClient):
        """只替换 socket 交互，保留客户端真实绑定校验与宿主配置 CAS。"""

        async def request(self, action: PluginControlRequestAction, **kwargs: object) -> object:
            self._binding()
            if action == "list":
                active_clients[:] = [replacement_client]
                publish_binding(replacement_client)
                return [{"desired_revision": "a" * 64}]
            return {"state": "completed"}

    original_client = Client(control_root, "original-instance", original_store.path)
    replacement_client = Client(control_root, "replacement-instance", replacement_store.path)
    active_clients.append(original_client)
    publish_binding(original_client)
    monkeypatch.setattr(
        "scripts.operations.runtime.plugin_management.bound_plugin_client", lambda _root: active_clients[0],
    )

    result = local_plugins(tmp_path, "enable", plugin_id="sample")

    assert result.get("error_code") == "plugin_control_instance_mismatch"
    assert result["exit_code"] == 2 and result["operation_id"] is not None
    assert original_store.get("sample") == original_configuration
    assert replacement_store.get("sample") == replacement_configuration


def test_local_read_queries_do_not_construct_configuration_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读动作交给绑定客户端核验，不为查询额外取得宿主配置对象。"""
    calls: list[PluginControlRequestAction] = []

    class Client(PluginControlClient):
        """查询走真实回执转换，配置路径一旦被额外消费立即失败。"""

        async def request(self, action: PluginControlRequestAction, **kwargs: object) -> object:
            calls.append(action)
            return {"state": "completed"} if action == "operation" else []

    client = Client(tmp_path, "fixture", tmp_path / "plugins.json")
    monkeypatch.setattr("scripts.operations.runtime.plugin_management.bound_plugin_client", lambda _root: client)
    actions: tuple[PluginControlAction, ...] = ("list", "status", "validate", "operation")
    for action in actions:
        result = local_plugins(tmp_path, action, plugin_id="sample" if action == "status" else None,
                               operation_id="original_one" if action == "operation" else None)
        assert result["exit_code"] == 0 and result["action"] == action
    assert calls == list(actions)


@pytest.mark.parametrize("action", ("configure", "validate-draft", "probe"))
def test_configuration_commands_send_candidate_and_original_identity_without_prequery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: PluginControlAction,
) -> None:
    """配置提交与草稿动作传递原修订；configure 不补 ID，探测不被旧回执查询短路。"""
    candidate = '{"expected_revision":1,"configuration":{"kind":"activation","enabled":false}}'
    if action == "probe":
        candidate = '{"expected_revision":1,"configuration":{"connection":{"endpoint":"https://example.com/mcp","auth_profile":"reader"}}}'
    model = PluginProbeDraft if action == "probe" else PluginConfigurationUpdate
    calls: list[tuple[PluginControlRequestAction, dict[str, object]]] = []

    class Client(PluginControlClient):
        async def request(self, action: PluginControlRequestAction, **kwargs: object) -> object:
            calls.append((action, kwargs))
            return ({"state": "pending"} if action == "probe" else
                    {"revision": 2} if action == "configure" else {"valid": True})

    client = Client(tmp_path, "fixture", tmp_path / "plugins.json")
    monkeypatch.setattr(runtime_plugin_management, "bound_plugin_client", lambda _root: client)
    identity = "probe_original" if action == "probe" else None
    result = local_plugins(tmp_path, action, plugin_id="sample", operation_id=identity,
                           configuration_json=candidate)
    assert result["exit_code"] == 0 and result["operation_id"] == identity
    assert calls == [(action, {"plugin_id": "sample", "operation_id": identity, "expected_revision": None,
                              "configuration": model.model_validate_json(candidate)})]


@pytest.mark.parametrize(("stage", "failure", "expected_code"), [
    ("client", PluginControlError("plugin_configuration_missing"), "plugin_configuration_missing"),
    ("store", PluginControlError("plugin_control_instance_mismatch"), "plugin_control_instance_mismatch"),
    ("store", FileNotFoundError("private binding path"), "plugin_control_unavailable"),
])
def test_local_binding_failure_returns_plugin_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, failure: Exception, expected_code: str,
) -> None:
    """初始绑定或宿主配置定位失败保持原操作身份，使用插件回执而非未预期的命令错误。"""
    class Client(PluginControlClient):
        """在绑定边界失败，禁止进入状态探测或配置修改。"""

        async def request(self, action: PluginControlRequestAction, **kwargs: object) -> object:
            raise failure

    def bind(_root: Path) -> PluginControlClient:
        if stage == "client":
            raise failure
        return Client(tmp_path, "fixture", tmp_path / "plugins.json")

    monkeypatch.setattr("scripts.operations.runtime.plugin_management.bound_plugin_client", bind)
    result = local_plugins(tmp_path, "enable", plugin_id="sample", operation_id="original_one")
    assert result == {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": "enable", "operation_id": "original_one",
                      "exit_code": 2, "error_code": expected_code}


@pytest.mark.parametrize("action", ["enable", "disable", "refresh"])
def test_plugin_cli_mutation_route_has_stable_identity(
    action: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """本机变更按实例属主进入同一合同，部署及混合目标仍要求 root，操作 ID 原样保留。"""
    from deploy.deploy import main

    parsed = parse_cli_arguments((OPERATOR_ENTRY_ARGUMENT, "plugins", action, "sample",
                                   "--operation-id", "original_one", "--runtime-root", "/app"))
    assert parsed.command_spec.name == "plugins-" + action
    assert parsed.plugin_id == "sample" and parsed.operation_id == "original_one"
    document = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": "original_one",
                "exit_code": 0, "result": {"state": "completed"}}
    local = Mock(return_value=document)
    monkeypatch.setattr("deploy.plugin_management.local_plugins", local)
    monkeypatch.setattr("deploy.control_plane.local_io.validate_control_python_runtime", Mock())
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    prefix = ("plugins-" + action, "sample", "--operation-id", "original_one")

    assert main((*prefix, "--runtime-root", "/app")) == 0
    assert json.loads(capsys.readouterr().out) == document
    local.assert_called_once_with(
        Path("/app").resolve(), action, plugin_id="sample", operation_id="original_one", configuration_json=None
    )
    for target in (("--deployment-root", "/deployment"),
                   ("--runtime-root", "/app", "--deployment-root", "/deployment")):
        assert main((*prefix, *target)) == 2
        diagnostic = json.loads(capsys.readouterr().err)
        assert diagnostic["issues"][0]["code"] in {"DEPLOYMENT_ROOT_REQUIRED", "DEPLOYMENT_HOST_UNSUPPORTED"}
    assert local.call_count == 1


@pytest.mark.parametrize("prefix", [(OPERATOR_ENTRY_ARGUMENT, "plugins", "status"), ("plugins-status",)])
def test_plugin_status_requires_one_positional_identity(prefix: tuple[str, ...]) -> None:
    """人工和机器状态查询都必须指定插件，缺失或旧可选入口在执行前拒绝。"""
    parsed = parse_cli_arguments((*prefix, "sample"))
    assert parsed.command_spec.name == "plugins-status" and parsed.plugin_id == "sample"
    for arguments in (prefix, (*prefix, "--plugin", "sample")):
        with pytest.raises(SystemExit) as rejected:
            parse_cli_arguments(arguments)
        assert rejected.value.code == 2


def test_plugin_status_help_declares_required_identity(capsys: pytest.CaptureFixture[str]) -> None:
    """帮助从唯一命令合同给出必填插件和可替换示例，不再展示旧筛选参数。"""
    with pytest.raises(SystemExit) as completed:
        parse_cli_arguments((OPERATOR_ENTRY_ARGUMENT, "plugins", "status", "--help"))
    assert completed.value.code == 0
    output = capsys.readouterr().out
    assert "plugin_id" in output and "lyfk plugins status <PLUGIN_ID>" in output
    assert "--plugin" not in output


@pytest.mark.parametrize("action", ["list", "validate"])
def test_plugin_catalog_queries_keep_optional_filter(action: str) -> None:
    """目录和配置验证仍可面向全部插件或显式筛选，状态查询收口不改变它们。"""
    prefix = (OPERATOR_ENTRY_ARGUMENT, "plugins", action)
    assert parse_cli_arguments(prefix).plugin_id is None
    assert parse_cli_arguments((*prefix, "--plugin", "sample")).plugin_id == "sample"


def test_revision_submission_keeps_deployment_read_only_on_unknown_outcome(tmp_path: Path) -> None:
    """宿主不保存启用状态；提交超时保留原操作 ID，实例负责持久策略与资源转换。"""
    store = configuration_store(tmp_path)
    initial = store.path.read_bytes()
    calls = []
    def request(action: PluginControlAction, plugin: str | None, identity: str | None,
                revision: str | None) -> dict[str, object]:
        calls.append(action)
        if action == "operation":
            return {"exit_code": 2, "error_code": "plugin_operation_unknown"}
        if action == "list":
            return {"exit_code": 0, "result": [{"desired_revision": "a" * 64}]}
        assert action == "enable" and plugin == "sample" and identity == "original_one" and revision == "a" * 64
        return {"exit_code": 2, "error_code": "plugin_control_outcome_unknown", "operation_id": identity}
    result = perform_plugin_action(request, "enable", plugin_id="sample", operation_id="original_one")
    assert result["operation_id"] == "original_one" and result["error_code"] == "plugin_control_outcome_unknown"
    assert calls == ["operation", "list", "enable"] and store.path.read_bytes() == initial


def test_offline_status_does_not_modify_desired_configuration(tmp_path: Path) -> None:
    """离线服务不会先写入一个之后重启才突然生效的管理状态。"""
    store = configuration_store(tmp_path)
    initial = store.get("sample")

    def request(action: PluginControlAction, plugin: str | None, identity: str | None,
                revision: str | None) -> dict[str, object]:
        """只允许一次状态探测。"""
        assert action == "list"
        return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "exit_code": 2, "error_code": "plugin_control_unavailable"}

    result = perform_plugin_action(request, "enable", plugin_id="sample")
    assert result["operation_id"] is not None and store.get("sample") == initial


@pytest.mark.parametrize("operation_id", ("", "请求", "request\n", "x" * 129))
def test_invalid_operation_identity_cannot_query_or_change_configuration(
    tmp_path: Path, operation_id: str,
) -> None:
    """显式非法身份不会被换成新 ID，也不能先探测或写入配置后才由服务拒绝。"""
    store = configuration_store(tmp_path)
    initial = store.path.read_bytes()

    def request(action: PluginControlAction, plugin: str | None, identity: str | None,
                revision: str | None) -> dict[str, object]:
        """身份不合法时不得触及实例控制端点。"""
        raise AssertionError("invalid operation identity reached the control endpoint")

    actions: tuple[PluginControlAction, ...] = ("enable", "operation")
    for action in actions:
        result = perform_plugin_action(request, action, plugin_id="sample", operation_id=operation_id)
        assert result["error_code"] == "plugin_operation_identity_invalid"
        assert result["operation_id"] == operation_id and result["exit_code"] == 2
    assert store.path.read_bytes() == initial


@pytest.mark.parametrize(("failure", "expected_code", "operation_id", "lost_stdout"), [
    (TimeoutError(), "plugin_control_unavailable", "-pending", False),
    (PluginControlError("plugin_control_unavailable"), "plugin_control_unavailable", "--help", False),
    (PluginControlError("plugin_operation_conflict"), "plugin_operation_conflict", "--deployment-root", False),
    (PluginControlError("plugin_operation_unknown"), "plugin_control_unavailable", "lookup_lost", True),
])
def test_receipt_query_failure_preserves_error_and_operation_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception, expected_code: str, operation_id: str,
    lost_stdout: bool,
) -> None:
    """查询旧回执失败时保留客户端的真实结论，不能据此改配置或判定 ID 已被其他操作占用。"""
    store = configuration_store(tmp_path)
    initial = store.get("sample")
    calls: list[PluginControlRequestAction] = []

    class Client(PluginControlClient):
        """只隔离端点交互，错误投影和宿主幂等流程使用真实实现。"""

        async def request(self, action: PluginControlRequestAction, **kwargs: object) -> object:
            calls.append(action)
            if action == "status":
                return []
            assert action == "operation" and kwargs["operation_id"] == operation_id
            raise failure

    client = Client(tmp_path, "fixture", store.path)
    monkeypatch.setattr(runtime_plugin_management, "bound_plugin_client", lambda _root: client)

    def run(arguments: tuple[str, ...], *, check: bool) -> CompletedCommand:
        """只替代 Docker 传输，宿主生成的参数继续交给真实 helper 解析和回执投影。"""
        assert not check
        module_index = arguments.index("-m")
        assert arguments[module_index + 1] == runtime_plugin_management.__name__
        output = io.StringIO()
        with monkeypatch.context() as patch, redirect_stdout(output):
            patch.setattr(sys, "argv", [arguments[module_index + 1], *arguments[module_index + 2:]])
            exit_code = runtime_plugin_management.main()
        return CompletedCommand(arguments, exit_code, "" if lost_stdout else output.getvalue(), "")

    runner = Mock(run=run)

    def request(action: PluginControlAction, plugin: str | None, identity: str | None,
                revision: str | None) -> dict[str, object]:
        return query_plugin_container(REPOSITORY_ROOT, "e" * 64, action, runner=runner,
                                      plugin_id=plugin, operation_id=identity, expected_revision=revision)

    result = perform_plugin_action(request, "enable", plugin_id="sample", operation_id=operation_id)
    assert result["error_code"] == expected_code and result["exit_code"] == 2
    assert result["operation_id"] == operation_id and result["action"] == "enable"
    assert calls == ["operation"] and store.get("sample") == initial


@pytest.mark.parametrize("deployment_kind", ("production", "workbench"))
@pytest.mark.parametrize("other_instance", (False, True))
def test_transition_binds_runtime_to_registered_native_or_formal_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment_kind: str, other_instance: bool,
) -> None:
    """工作台控制目录与数据根分离仍可预览；另一实例的运行根在读取数据库前拒绝。"""
    runtime_root = tmp_path / "data"
    control_root = (tmp_path / "config" if deployment_kind == "workbench" else runtime_root)
    binding: dict[str, object] = {"deployment_kind": deployment_kind,
               "control_root": str(control_root / ".local_control" / "storage-generation"),
               "upload_root": str(runtime_root / "uploads") if deployment_kind == "workbench" else None,
               "profile_file": str(tmp_path / "migration.json")}
    profiles: list[Path] = []

    def read_database_profile(path: Path) -> None:
        profiles.append(path)
        raise LookupError("reached_registered_database")

    monkeypatch.setattr(plugin_transition, "load_postgres_profile", read_database_profile)
    arguments = argparse.Namespace(runtime_root=tmp_path / "other" if other_instance else runtime_root)
    error, message = ((ValueError, "plugin_transition_instance_root_mismatch") if other_instance
                      else (LookupError, "reached_registered_database"))
    with pytest.raises(error, match=message):
        asyncio.run(plugin_transition._run(arguments, binding))
    assert profiles == ([] if other_instance else [tmp_path / "migration.json"])


@pytest.mark.parametrize(("action", "preview", "query_receipt"), [
    ("register", True, False), ("register", False, True), ("resume", True, True),
])
@pytest.mark.parametrize("broken_output", (False, True))
def test_transition_failure_preserves_preview_mode_and_receipt_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str, preview: bool, query_receipt: bool, broken_output: bool,
) -> None:
    """新计划预览没有持久回执；执行或恢复失败仍需保留原操作的查询指引。"""
    monkeypatch.setattr(sys, "argv", ["plugin-transition", "--binding", str(tmp_path / "absent-binding.json"),
        "--runtime-root", str(tmp_path), "--deployment-file", str(tmp_path / "plugins.json"),
        action, "--operation-id", "original_one", *(["--preview"] if preview else [])])

    class BrokenOutput(io.StringIO):
        """仅隔离已关闭的输出通道，参数解析与失败回执仍走真实入口。"""

        def write(self, text: str) -> int:
            raise BrokenPipeError("fixture output closed")

    output = BrokenOutput() if broken_output else io.StringIO()
    with redirect_stdout(output):
        assert plugin_transition.main() == 2
    assert list(tmp_path.iterdir()) == []
    diagnostic = capsys.readouterr().err
    if broken_output:
        assert "无法输出" in diagnostic
        assert ("查询或显式恢复" in diagnostic) is query_receipt
        return
    assert diagnostic == ""
    document = runtime_document(output.getvalue(), action, 2)
    assert document["preview"] is preview
    assert document["operation_id"] == "original_one"
    assert document["error_code"] == "plugin_transition_failed_closed"
    rendered = render_human_document(CliDocumentResult(PLUGIN_MANAGEMENT_SCHEMA, document, human_context={
        "operation_query_argv": ["lyfk", "plugins", "resume", "--preview"],
    }))
    assert ("后续查询：" in rendered) is query_receipt
    if query_receipt:
        assert "lyfk plugins resume --preview -- original_one" in rendered


@pytest.mark.parametrize("outcome", [
    "success", "failure", "empty", "other-action", "other-operation", "other-preview", "integer-preview",
    "missing-preview", "stdout-truncated", "stderr-truncated", "runner-failure", "interrupted", "binding-invalid",
    "generation-missing", "generation-mismatch",
])
def test_transition_receipt_is_bound_to_original_request_and_complete_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    """派发后无有效回执仍保留原身份；绑定失败在派发前拒绝，取消继续传播。"""
    operation_id = "-original_one"
    binding = Mock(spec=ApplicationPostgresBinding, storage_generation="generation_1",
        python_executable=Path(sys.executable), code_root=tmp_path / "original_installation",
        generation_binding=tmp_path / "generation.json", deployment_kind="production")
    from agent_contracts.deployment.configuration import deployment_input_specs_by_derived_value_kind

    generation_key = deployment_input_specs_by_derived_value_kind()["storage_generation"].name
    selected = SimpleNamespace(instance_root=tmp_path, active_release=REPOSITORY_ROOT,
        deployment_layout=SimpleNamespace(root=tmp_path),
        profile={"PLUGIN_CONFIGURATION_HOST_FILE": str(tmp_path / "plugins.json")})
    args = parse_cli_arguments((OPERATOR_ENTRY_ARGUMENT, "plugins", "register", "research",
        f"--operation-id={operation_id}", "--expected-revision", "0", "--expected-deployment-sha256", "a" * 64,
        "--deployment-file", str(tmp_path / "proposed.json"), "--deployment-root", str(tmp_path)))
    receipt: dict[str, object] = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": "register",
        "operation_id": operation_id, "preview": False, "exit_code": 0 if outcome == "success" else 2}
    if outcome != "success":
        receipt["error_code"] = "plugin_transition_failed_closed"
    if outcome == "other-action":
        receipt["action"] = "resume"
    elif outcome == "other-operation":
        receipt["operation_id"] = "other_operation"
    elif outcome == "other-preview":
        receipt["preview"] = True
    elif outcome == "integer-preview":
        receipt["preview"] = 0
    elif outcome == "missing-preview":
        del receipt["preview"]
    calls: list[tuple[str, ...]] = []
    interruption = KeyboardInterrupt()

    def run(arguments: tuple[str, ...], *, check: bool, env: object) -> CompletedCommand:
        assert check is False
        roots = json.loads(arguments[5])
        assert str(binding.code_root) not in roots and str(selected.active_release) in roots
        child = plugin_transition.build_parser().parse_args(
            arguments[arguments.index("scripts.operations.plugin_transition") + 1:])
        assert child.operation_id == operation_id and child.preview is False
        calls.append(tuple(arguments))
        if outcome == "interrupted":
            raise interruption
        if outcome == "runner-failure":
            raise DeploymentControlError(Diagnostic("EXTERNAL_COMMAND_OUTPUT_INCOMPLETE", "command",
                "受控外部命令的输出管道未能完整收口", "核对已执行操作"))
        return CompletedCommand(tuple(arguments), 0 if outcome == "success" else 2,
            "" if outcome == "empty" else json.dumps(receipt), "",
            stdout_truncated=outcome == "stdout-truncated", stderr_truncated=outcome == "stderr-truncated")

    def validate_binding(value: ApplicationPostgresBinding) -> None:
        assert value is binding
        if outcome == "binding-invalid":
            raise ValueError("fixture_binding_invalid")

    def read_active_environment(path: Path, *, label: str) -> dict[str, str]:
        """真实 Profile 不含派生代次；只有当前冻结发行可提供对应值。"""
        from agent_contracts.deployment.layout import DeploymentReleaseLayout

        assert path == DeploymentReleaseLayout(selected.active_release).resolved_environment
        assert label == "active environment" and generation_key not in selected.profile
        if outcome == "generation-missing":
            return {}
        return {generation_key: "other_generation" if outcome == "generation-mismatch"
                else binding.storage_generation}

    # 宿主受管权限与进程运输单独隔离，命令构造、严格回执读取和上层呈现保持真实实现。
    monkeypatch.setattr(application_postgres, "load_application_postgres_binding", lambda _path: binding)
    monkeypatch.setattr(application_postgres, "_validate_generation_binding", validate_binding)
    monkeypatch.setattr("deploy.control_plane.local_io.parse_env_file", read_active_environment)
    monkeypatch.setattr(application_postgres, "_validate_host_resource",
                        lambda name, value: None if (name, value) == ("code_root", str(selected.active_release))
                        else pytest.fail("插件维护没有使用当前发行根"))
    monkeypatch.setattr(cli_handlers, "_operator_context", lambda _args: selected)
    execution = Mock(spec=CliExecutionContext, runner=Mock(run=run))
    if outcome == "interrupted":
        with pytest.raises(KeyboardInterrupt) as captured:
            cli_handlers._handle_plugin_transition(args, execution)
        assert captured.value is interruption and len(calls) == 1
        return
    result = cli_handlers._handle_plugin_transition(args, execution)
    if outcome in {"binding-invalid", "generation-missing", "generation-mismatch"}:
        assert calls == [] and result.document["error_code"] == "plugin_transition_binding_invalid"
        assert "operation_id" not in result.document
        return
    assert len(calls) == 1
    assert result.document["operation_id"] == operation_id and result.document["preview"] is False
    if outcome in {"success", "failure", "stderr-truncated"}:
        assert result.document == receipt
    else:
        expected = ("EXTERNAL_COMMAND_OUTPUT_INCOMPLETE" if outcome == "runner-failure"
                    else "plugin_transition_result_unavailable")
        assert result.document["exit_code"] == 2 and result.document["error_code"] == expected
    rendered = render_human_document(result)
    assert "后续查询：" in rendered and f"-- {operation_id}" in rendered


@pytest.mark.parametrize(("action", "operation_id", "outcome", "expected_code"), [
    ("configure", None, "empty", "plugin_control_outcome_unknown"),
    ("configure", "configuration_one", "runner-failure", "EXTERNAL_COMMAND_OUTPUT_INCOMPLETE"),
    ("disable", "disable_one", "stdout-truncated", "plugin_control_outcome_unknown"),
    ("configuration", None, "empty", "plugin_control_unavailable"),
    ("configure", None, "other-operation", "plugin_control_outcome_unknown"),
    ("configure", None, "success", None),
    ("configure", None, "stderr-truncated", "plugin_configuration_conflict"),
])
def test_container_receipt_loss_preserves_submission_or_query_semantics(
    action: PluginControlRequestAction, operation_id: str | None,
    outcome: str, expected_code: str | None,
) -> None:
    """容器回执缺失时保持原提交身份；配置未提供请求 ID 时保持 None。"""
    receipt: dict[str, object] = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action,
        "operation_id": operation_id, "exit_code": 0 if outcome == "success" else 2}
    if outcome == "success":
        receipt["result"] = {"plugin_id": "sample", "revision": 2}
    else:
        receipt["error_code"] = "plugin_configuration_conflict"
    if outcome == "other-operation":
        receipt["operation_id"] = "unrelated_operation"
    calls: list[tuple[str, ...]] = []

    def run(arguments: tuple[str, ...], *, check: bool) -> CompletedCommand:
        assert check is False
        calls.append(arguments)
        if outcome == "runner-failure":
            raise DeploymentControlError(Diagnostic("EXTERNAL_COMMAND_OUTPUT_INCOMPLETE", "command",
                "受控外部命令的输出管道未能完整收口", "核对已执行操作"))
        return CompletedCommand(arguments, 0 if outcome == "success" else 2,
            "" if outcome == "empty" else json.dumps(receipt), "",
            stdout_truncated=outcome == "stdout-truncated", stderr_truncated=outcome == "stderr-truncated")

    result = query_plugin_container(REPOSITORY_ROOT, "e" * 64, action, runner=Mock(run=run),
        plugin_id="sample", operation_id=operation_id, expected_revision="a" * 64 if action == "disable" else None,
        configuration_json=(json.dumps({"expected_revision": 1,
            "configuration": {"kind": "activation", "enabled": False}}) if action == "configure" else None))
    assert len(calls) == 1
    assert result["action"] == action and result["operation_id"] == operation_id
    if outcome in {"success", "stderr-truncated"}:
        assert result == receipt
    else:
        assert result["exit_code"] == 2 and result["error_code"] == expected_code


@pytest.mark.parametrize(("action", "payload", "read_error", "close_error", "expected_code"), [
    ("enable", b"", None, False, "plugin_control_outcome_unknown"),
    ("disable", b"", ConnectionResetError(), False, "plugin_control_outcome_unknown"),
    ("probe", b"", ConnectionResetError(), False, "plugin_control_outcome_unknown"),
    ("configure", b"", ConnectionResetError(), False, "plugin_control_outcome_unknown"),
    ("configure", b'{"ok":false,"error_code":"plugin_configuration_conflict"}\n', None, False,
     "plugin_configuration_conflict"),
    ("list", b"", None, False, "plugin_control_frame_invalid"),
    ("list", b"", "deadline", False, "plugin_control_unavailable"),
    ("configure", b"", "deadline", False, "plugin_control_outcome_unknown"),
    ("enable", b"", "deadline", False, "plugin_control_outcome_unknown"),
    ("enable", b"", "connect_deadline", False, "plugin_control_unavailable"),
    ("enable", b'{"ok":true,"result":{"state":"pending"}}\n', None, "deadline", None),
    ("configure", b'{"ok":false,"error_code":"plugin_configuration_conflict"}\n', None, "deadline",
     "plugin_configuration_conflict"),
    pytest.param("enable", b"", "external_cancel", "blocked", None, id="external-cancel"),
    ("enable", b'{"ok":false,"error_code":"plugin_configuration_conflict"}\n', None, True,
     "plugin_configuration_conflict"),
    ("enable", b'{"ok":true,"result":{"state":"pending"}}\n', None, True, None),
    pytest.param("configure", b'{"ok":true,"result":{"plugin_id":"sample","revision":2}}\n',
                 None, False, None, id="large-configuration"),
])
def test_control_receipt_preserves_submission_outcome_after_transport_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: PluginControlRequestAction, payload: bytes,
    read_error: OSError | str | None, close_error: bool | str, expected_code: str | None,
) -> None:
    """提交后失联保持未知；有效回执不被连接清理失败覆盖，只读请求保留原错误。"""
    async def scenario() -> None:
        client = PluginControlClient(tmp_path, "fixture", tmp_path / "plugins.json")
        reader = asyncio.StreamReader()
        if isinstance(read_error, OSError):
            reader.set_exception(read_error)
        elif read_error not in {"deadline", "external_cancel"}:
            reader.feed_data(payload)
            reader.feed_eof()
        async def blocked(*_args: object, **_kwargs: object) -> None:
            await asyncio.Future()

        sent: list[bytes] = []
        writer = Mock(write=sent.append, drain=AsyncMock(),
                      wait_closed=AsyncMock(side_effect=(blocked if close_error in {"deadline", "blocked"} else
                          ConnectionResetError() if close_error else None)))
        identity = None if action in {"list", "configure"} else "original_one"
        update = (PluginConfigurationUpdate.model_validate({"expected_revision": 1,
                  "configuration": {"kind": "activation", "enabled": False}}) if action == "configure" else None)
        if action == "configure" and expected_code is None:
            tools = [{"remote_name": f"read_{index}", "local_ref": f"read_{index}",
                      "authorization_ref": "research.read", "description": "d"} for index in range(32)]
            document = {"expected_revision": 1, "configuration": {
                "kind": "mcp", "admission_profile_ref": "research",
                "connection": {"endpoint": "https://mcp.example.com/mcp", "auth_profile": "reader"},
                "tools": tools,
            }}
            base_size = len(PluginConfigurationUpdate.model_validate(document).model_dump_json().encode("utf-8"))
            padding, remainder = divmod(64 * 1024 - base_size, len(tools))
            for index, tool in enumerate(tools):
                tool["description"] += "d" * (padding + (index < remainder))
            update = PluginConfigurationUpdate.model_validate(document)
            candidate = tmp_path / "configuration.json"
            candidate.write_bytes(update.model_dump_json().encode("utf-8"))
            candidate_payload = plugin_configuration_payload(candidate)
            assert candidate_payload is not None and len(candidate_payload.encode("utf-8")) == 64 * 1024
        with monkeypatch.context() as patch:
            # 本组验证帧传输和回执分类，端点身份已由真实 socket 用例核验。
            patch.setattr(client, "_binding", lambda: {"owner_uid": 0})
            patch.setattr(Path, "stat", lambda *_a, **_k: os.stat_result((stat.S_IFSOCK | 0o600, 0, 0, 1, 0, 0,
                                                                        0, 0, 0, 0)))
            patch.setattr("app.infrastructure.plugins.control._socket_address", lambda path: nullcontext(str(path)))
            patch.setattr("app.infrastructure.plugins.control._peer_uid", lambda _writer: 0)
            connect = (AsyncMock(side_effect=blocked) if read_error == "connect_deadline"
                       else AsyncMock(return_value=(reader, writer)))
            patch.setattr(asyncio, "open_unix_connection", connect, raising=False)
            if read_error in ("deadline", "connect_deadline") or close_error == "deadline":
                original_timeout = asyncio.timeout
                patch.setattr(asyncio, "timeout", lambda _delay: original_timeout(0))
                original_timeout_at = asyncio.timeout_at
                patch.setattr(asyncio, "timeout_at", lambda _deadline: original_timeout_at(
                    asyncio.get_running_loop().time()))
            request = query_plugin_client(client, action, plugin_id=None if action == "list" else "sample",
                                          operation_id=identity,
                                          expected_revision=None if action in {"list", "configure"} else "a" * 64,
                                          configuration=update)
            if read_error == "external_cancel":
                task = asyncio.create_task(request)
                try:
                    await asyncio.sleep(0)
                    assert len(sent) == 1 and json.loads(sent[0])["operation_id"] == identity
                    task.cancel("original cancellation")
                    await asyncio.sleep(0)
                    assert task.done()
                    with pytest.raises(asyncio.CancelledError) as cancelled:
                        await task
                    assert cancelled.value.args == ("original cancellation",)
                    writer.close.assert_called_once()
                    writer.wait_closed.assert_not_awaited()
                finally:
                    if not task.done():
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                return
            result = await request
        if read_error == "connect_deadline":
            assert not sent and not writer.close.called and not writer.wait_closed.called
        else:
            assert len(sent) == 1 and writer.close.called and writer.wait_closed.await_count == 1
            assert json.loads(sent[0])["schema"] == PLUGIN_MANAGEMENT_SCHEMA
        if action == "configure":
            assert "operation_id" not in json.loads(sent[0])
            assert update is not None and json.loads(sent[0])["configuration"] == update.model_dump(mode="json")
        assert result["operation_id"] == identity and result["action"] == action
        if expected_code is None:
            assert result["exit_code"] == 0 and result["result"] == json.loads(payload)["result"]
            if action == "configure":
                assert len(sent[0]) > 64 * 1024
        else:
            assert result["exit_code"] == 2 and result["error_code"] == expected_code

    asyncio.run(scenario())


@pytest.mark.parametrize("target_kind,operation_id,action,error_code", [
    ("local", "original_one", "enable", None), ("local-relative", "-pending", "enable", None),
    ("deployment", "--help", "enable", None), ("installed", "-pending", "enable", None),
    ("local-relative", None, "configure", "plugin_control_outcome_unknown"),
    ("deployment", None, "configure", "plugin_configuration_conflict"),
    ("installed", "configuration_1", "configure", "plugin_control_outcome_unknown"),
])
def test_human_query_preserves_bound_entry_and_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_kind: str, operation_id: str | None,
    action: PluginControlAction, error_code: str | None,
) -> None:
    """查询保留原入口及词法规范化的实例根，空格、引号和选项形状的 ID 不改变目标。"""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source lyfk status 'tree'"
    python = str(tmp_path / "project  'python'" / "python")
    target = tmp_path / "instance  'with spaces'"
    monkeypatch.setattr(cli_handlers, "REPOSITORY_ROOT", source)
    monkeypatch.setattr(cli_handlers, "sys", SimpleNamespace(executable=python))
    document: dict[str, object] = {
        "schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": operation_id,
        "exit_code": 0 if error_code is None else 2,
        **({"result": {"plugin_id": "sample", "state": "pending"}} if error_code is None
           else {"error_code": error_code}),
    }
    local = Mock(side_effect=lambda _root, action, **_kwargs: {**document, "action": action})
    managed = Mock(side_effect=lambda _context, action, **_kwargs: {**document, "action": action})
    monkeypatch.setattr("deploy.plugin_management.local_plugins", local)
    monkeypatch.setattr("deploy.operator_control.managed_plugins", managed)
    selected = SimpleNamespace(profile={"DEPLOY_COMMAND_NAME": "lyfk-beta"},
                               deployment_layout=SimpleNamespace(root=target))
    monkeypatch.setattr(cli_handlers, "_operator_context", lambda _args: selected)
    local_target = target_kind.startswith("local")
    selection = ("--runtime-root" if local_target else "--deployment-root",
                 str(Path("nested 'directory'", "..", target.name)) if target_kind == "local-relative" else str(target))
    arguments = (f"--operation-id={operation_id}",) if operation_id is not None else ()
    if action == "configure":
        candidate = tmp_path / "configuration 'candidate'.json"
        candidate.write_text('{"expected_revision":1,"configuration":{"kind":"activation","enabled":false}}',
                             encoding="utf-8")
        arguments = (*arguments, "--configuration-file", str(candidate))
    args = parse_cli_arguments((OPERATOR_ENTRY_ARGUMENT, "plugins", action, "sample", *arguments, *selection))
    if target_kind == "installed":
        args.bound_deployment_root = target
    execution = Mock(spec=CliExecutionContext)
    result = cli_handlers._handle_plugins(args, execution)
    assert result.document == document
    rendered = render_human_document(result, command_name="lyfk-beta")
    lines = rendered.splitlines()
    query_action = "configuration" if action == "configure" else "operation"
    query_identity = "sample" if action == "configure" else operation_id
    label = "核对当前修订：" if action == "configure" else "后续查询："
    argv = shlex.split(lines[lines.index(label) + 1])
    assert argv[-2:] == ["--", query_identity]
    if action == "configure":
        assert error_code is not None and error_code in rendered
        assert ("配置保存结果未知" in rendered) == (error_code == "plugin_control_outcome_unknown")
        complete_argv = shlex.split(lines[lines.index("读取完整非秘密配置（JSON）：") + 1])
        assert complete_argv[:3] == [python, "-B", str(source / "deploy/deploy.py")]
        complete = parse_cli_arguments(tuple(complete_argv[3:]))
        assert complete.operator_mode is False and complete.command_spec.name == "plugins-configuration"
        assert complete.plugin_id == "sample"
        assert (complete.runtime_root, complete.deployment_root) == ((target, None) if local_target else (None, target))
        if operation_id is not None:
            operation_query = shlex.split(lines[lines.index("资源转换回执：") + 1])
            assert operation_query[-2:] == ["--", operation_id]
            assert "未查到回执不能证明配置未保存" in rendered
        else:
            assert "资源转换回执：" not in lines
    if target_kind == "installed":
        assert argv == [str(host_entry_path("lyfk-beta")), "plugins", query_action, "--", query_identity]
        query = parse_cli_arguments((OPERATOR_ENTRY_ARGUMENT, *argv[1:]))
        query.bound_deployment_root = query.deployment_root = target
    else:
        assert argv[:3] == [python, "-B", str(source / "deploy/deploy.py")]
        query = parse_cli_arguments(tuple(argv[3:]))
        assert (query.runtime_root, query.deployment_root) == ((target, None) if local_target else (None, target))
    assert query.command_spec.name == "plugins-" + query_action
    if query_action == "configuration":
        assert query.plugin_id == "sample"
    else:
        assert query.operation_id == operation_id
    assert query.command_spec.effect.value == "read_only"
    if action == "configure" and target_kind == "installed":
        query = complete
    cli_handlers._handle_plugins(query, execution)
    if local_target:
        local.assert_called_with(
            target, query_action, plugin_id="sample" if query_action == "configuration" else None,
            operation_id=None if query_action == "configuration" else operation_id, configuration_json=None
        )
        managed.assert_not_called()
    else:
        managed.assert_called_with(selected, query_action, runner=execution.runner,
                                   plugin_id="sample" if query_action == "configuration" else None,
                                   operation_id=None if query_action == "configuration" else operation_id,
                                   configuration_json=None)
        local.assert_not_called()
