"""验证人工嵌套路由与稳定 flat JSON 机器接口共享同一命令登记。"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

import deploy.control_plane.candidate as cli_dependency_candidate
import deploy.control_plane.local_io as cli_dependency_local_io
import deploy.control_plane.planning as cli_dependency_planning
import deploy.control_plane.promotion as cli_dependency_promotion
import deploy.control_plane.state_store as cli_dependency_state_store
import deploy.operator_control as cli_dependency_operator_control
from agent_contracts.deployment.container import (
    DEPLOYMENT_SERVICE_ROLES,
    OPERATOR_ENTRY_ARGUMENT,
)
from agent_contracts.deployment.layout import DeploymentLayout
from agent_contracts.deployment.release import (
    DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from deploy import cli_commands, cli_handlers
from deploy import deploy as deployment_cli
from deploy import operator_control as operator
from deploy.cli_contract import (
    RELEASE_SUMMARY_SCHEMA,
    ArgumentProjection,
    CliDocumentResult,
    CliExecutionContext,
    CliStreamColorMode,
    CliStreamResult,
    CliTimeoutClass,
    DeploymentCommandEffect,
    DeploymentCommandSpec,
    HelpExample,
    HelpExampleKind,
    render_help_example,
    validate_command_specs,
)
from deploy.cli_presentation import TerminalCapabilities
from deploy.control_plane.contracts import (
    DEPLOYMENT_CONFIRMATION_ENVIRONMENT,
    DEPLOYMENT_EXPORT_SCHEMA,
    PACKAGE_PLAN_SCHEMA,
    RUN_SCHEMA,
    DeploymentControlError,
    DeploymentRunStatus,
    Diagnostic,
    OperationalWarningCode,
    decode_journal_operational_warnings,
)
from deploy.json_contract import canonical_json_bytes
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from scripts.docs.sync_operator_cli_reference import render_operator_cli_reference
from tests.unit.deployment.support import TEST_CONTROL_ENVIRONMENT, StaticCommandRunner


def _parse_operator(*arguments: str) -> argparse.Namespace:
    """通过 ``lyfk`` 使用的入口标记解析一组人工参数。

    参数:
        arguments（str）表示 ``lyfk`` 程序名之后的人工命令参数序列。

    返回:
        argparse.Namespace: 已绑定统一命令登记项的人工参数。
    """

    return cli_commands.parse_cli_arguments((OPERATOR_ENTRY_ARGUMENT, *arguments))


def test_profile_import_requires_bound_inputs_and_forwards_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """导入要求知识安装和同机保护输入，保留目录项并拒绝输入链接。"""
    output = tmp_path / "profile.json"
    environment = tmp_path / "complete.env"
    environment.write_text("VALUE=1\n", encoding="utf-8")
    if os.name == "posix":
        output.symlink_to(tmp_path / "missing-profile.json")
        alias = tmp_path / "environment-alias.env"
        alias.symlink_to(environment)
        environment = alias
    arguments = ("profile-import", "--env", str(environment), "--output", str(output))
    protected = tmp_path / "protected-instances.json"
    knowledge = tmp_path / "knowledge-installation.json"
    bindings = (("--protected-instances-file", str(protected)), ("--knowledge-installation", str(knowledge)))
    for provided in bindings:
        with pytest.raises(SystemExit):
            cli_commands.parse_cli_arguments((*arguments, *provided))
    parsed = cli_commands.parse_cli_arguments((*arguments, *bindings[0], *bindings[1]))
    captured: dict[str, object] = {}

    def imported(**values: object) -> dict[str, object]:
        """只记录边界输入，不创建或覆盖任何 Profile 文件。"""
        captured.update(values)
        return {}

    with monkeypatch.context() as capture:
        capture.setattr(cli_dependency_planning, "import_profile", imported)
        cli_handlers._handle_profile_import(parsed, _execution(StaticCommandRunner({})))
    assert captured["env_file"] == environment
    assert captured["protected_instances_file"] == protected
    assert captured["knowledge_installation"] == knowledge
    assert captured["output"] == output
    if os.name == "posix":
        with pytest.raises(DeploymentControlError) as rejected:
            cli_handlers._handle_profile_import(parsed, _execution(StaticCommandRunner({})))
        assert rejected.value.diagnostics[0].code == "ENV_FILE_INVALID"


def test_operator_control_imports_without_database_driver() -> None:
    """纯标准库宿主可加载运行及候选控制面；只有数据库证据读取需要驱动。"""
    code = (
        "import sys; from pathlib import Path; from types import SimpleNamespace; "
        f"sys.path[:0] = {[str(ROOT / 'src'), str(ROOT)]!r}; "
        "import deploy.operator_control; import deploy.control_plane.candidate; "
        "from agent_contracts.deployment.storage.generation import StoragePhase; "
        "from deploy.evidence_sources import active_database_profiles, EvidenceSourceError; "
        "state = SimpleNamespace(phase=StoragePhase.ACTIVE, active=object())\n"
        "try:\n"
        "    active_database_profiles(Path('/unused'), state)\n"
        "except EvidenceSourceError as error:\n"
        "    assert error.code == 'POSTGRES_DRIVER_UNAVAILABLE', error.code\n"
        "else:\n"
        "    raise AssertionError('database driver unexpectedly available')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-IBS", "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="部署清单 CLI 使用 Linux 文件归属与可信父链")
def test_deployment_export_delivers_partial_report_and_rejects_conflicting_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无活动配置仍交付明确缺口；互斥输出在读取现场材料前拒绝。"""

    from deploy import deployment_export

    layout = DeploymentLayout(tmp_path / "deployment")
    layout.root.mkdir(mode=0o700)
    parsed = _parse_operator("deployment-export", "--deployment-root", str(layout.root))
    result = cli_handlers._handle_deployment_export(parsed, _execution(StaticCommandRunner({})))
    assert result.document["saved"] is True
    assert result.document["collection_status"] == "partial"
    assert parsed.command_spec.output.exit_code(result.document) == 1
    output = Path(str(result.document["output"]))
    assert output.parent == layout.exports
    report = json.loads(output.read_bytes())
    assert report["schema"] == DEPLOYMENT_EXPORT_SCHEMA
    assert report["observations"]["status"] == "not_requested"

    monkeypatch.setattr(deployment_export, "collect_deployment_export",
                        lambda **_kwargs: pytest.fail("输出冲突不得采集现场材料"))
    parsed = _parse_operator("deployment-export", "--deployment-root", str(layout.root),
                             "--stdout", "--output", str(output))
    with pytest.raises(DeploymentControlError) as failure:
        cli_handlers._handle_deployment_export(parsed, _execution(StaticCommandRunner({})))
    assert failure.value.diagnostics[0].code == "EXPORT_OUTPUT_CONFLICT"


@dataclasses.dataclass
class _RecordingInteraction:
    """记录 handler 预览和确认，不依赖进程全局标准流。"""

    operator_mode: bool = True
    stdin_tty: bool = True
    stderr_tty: bool = True
    stdout_tty: bool = True
    previews: list[CliDocumentResult] = dataclasses.field(default_factory=list)
    confirmations: list[tuple[str, str | None]] = dataclasses.field(default_factory=list)

    def show_preview(self, result: CliDocumentResult) -> None:
        self.previews.append(result)

    def confirmation(self, expected: str, provided: str | None) -> str | None:
        self.confirmations.append((expected, provided))
        return provided if provided is not None else expected


def _execution(
    runner: StaticCommandRunner,
    interaction: _RecordingInteraction | None = None,
) -> CliExecutionContext:
    """构造 direct handler 测试所需的执行上下文。"""

    return CliExecutionContext(lambda: runner, interaction or _RecordingInteraction())


@pytest.mark.parametrize("operator", (False, True))
def test_package_plan_handoff_preserves_route_before_any_host_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operator: bool,
) -> None:
    """包计划在宿主查询和准备写入前交接，人工固定参数不混入机器参数集合。"""

    from deploy.control_plane import management_runtime

    arguments = ["--profile", str(tmp_path / "profile.env"), "--source-root", str(tmp_path), "--package"]
    original = (cli_commands.build_operator_parser().parse_args(["release", "plan", *arguments]) if operator
                else cli_commands.build_parser().parse_args(["plan", *arguments, "--mode", "production"]))

    class ManagerReplaced(Exception):
        pass

    def handoff(source: Path, *, argv: tuple[str, ...]) -> None:
        assert source == tmp_path
        received = cli_commands.parse_cli_arguments(argv)
        assert received.command_spec is original.command_spec
        assert received.mode == original.mode
        assert received.profile == original.profile and received.source_root == original.source_root
        assert received.package_input and received.operator_mode is operator
        raise ManagerReplaced

    monkeypatch.setattr(management_runtime, "handoff_package_manager", handoff)
    context = CliExecutionContext(lambda: pytest.fail("交接前不应取得宿主命令执行器"),
                                  _RecordingInteraction(operator_mode=operator))
    with pytest.raises(ManagerReplaced):
        cli_handlers._handle_plan(original, context)
    assert list(tmp_path.iterdir()) == []


def _operator_invocation(spec: DeploymentCommandSpec) -> tuple[str, ...]:
    """从命令 catalog 派生一组满足必填参数的最小 Operator 调用。"""

    arguments = list(spec.operator_path)
    for argument in spec.arguments:
        if argument.operator_projection is not ArgumentProjection.VISIBLE:
            continue
        if not argument.positional and not argument.required:
            continue
        value = argument.choices[0] if argument.choices else ("1" if argument.value_type is int else "VALUE")
        if not argument.positional:
            arguments.append(argument.names[0])
        arguments.append(value)
    return tuple(arguments)


def test_command_handlers_must_match_the_static_catalog() -> None:
    """处理器键闭合且与命令逐项对应，禁止未登记的执行入口。"""
    from deploy.cli_catalog import COMMAND_DESCRIPTIONS

    bound = cli_commands.bind_commands(cli_handlers.HANDLERS)
    assert [(spec.name, spec.handler) for spec in bound] == [
        (item.name, cli_handlers.HANDLERS[item.handler_key]) for item in COMMAND_DESCRIPTIONS
    ]
    missing = dict(cli_handlers.HANDLERS)
    missing.pop("deploy")
    with pytest.raises(RuntimeError, match="处理器与声明不一致"):
        cli_commands.bind_commands(missing)
    with pytest.raises(RuntimeError, match="处理器与声明不一致"):
        cli_commands.bind_commands({**cli_handlers.HANDLERS, "extra": cli_handlers.HANDLERS["deploy"]})


def test_operator_route_registry_keeps_low_level_machine_commands_private() -> None:
    """catalog 只显式断言必要边界，不在测试中复制完整 Operator 路由表。"""

    specs = {spec.name: spec for spec in cli_commands.COMMAND_SPECS}

    assert specs["plan"].operator_path == ("release", "plan")
    assert all(
        not specs[name].operator_path for name in ("profile-import", "candidate", "promote", "backup-prune-preview")
    )


def test_backup_verify_accepts_the_same_instance_target_in_both_routes(tmp_path: Path) -> None:
    """人工与机器备份验证都接受明确部署根，目标原样交给统一实例解析器。"""
    arguments = ("--deployment-root", str(tmp_path), "--backup-set-ref", "backup-latest")
    for invocation in (("--operator", "backup", "verify", *arguments), ("backup-verify", *arguments)):
        parsed = cli_commands.parse_cli_arguments(invocation)
        assert parsed.deployment_root == tmp_path
        assert parsed.backup_set_ref == "backup-latest"


def test_bound_instance_name_is_used_by_help_examples_and_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    """帮助只需冻结身份；实例材料缺失仍须在正常命令执行前拒绝。"""

    from deploy.control_plane.instance import instance_materials, project_instance

    layout = DeploymentLayout(tmp_path / "deployment")
    release = layout.release_layout("release-beta")
    binding, _, _ = project_instance(
        {"DEPLOYMENT_ROOT": str(layout.root), "DEPLOY_COMMAND_NAME": "lyfk-beta",
         "DEPLOY_NETWORK_CIDR": "172.29.44.0/24"},
        cli_dependency_planning.load_release_runtime_policy(ROOT),
        cli_dependency_local_io.load_json_file(
            cli_dependency_planning.release_input_path(ROOT, "runtime_topology_digest"), label="topology",
        ),
    )
    for path, content in instance_materials(binding, release).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    release.instance_runtime_topology.unlink()
    monkeypatch.setattr(cli_commands, "REPOSITORY_ROOT", release.root)
    monkeypatch.setattr(deployment_cli, "REPOSITORY_ROOT", release.root)
    prefix = ("--operator", "--bound-deployment-root", str(layout.root))
    with pytest.raises(SystemExit) as captured:
        cli_commands.parse_cli_arguments((*prefix, "status", "--help"))
    assert captured.value.code == 0
    help_text = capsys.readouterr().out
    assert "用法: lyfk-beta status" in help_text
    assert "可直接运行：lyfk-beta status" in help_text
    with pytest.raises(SystemExit) as captured:
        cli_commands.parse_cli_arguments((*prefix, "status", "--unknown"))
    assert captured.value.code == 2
    assert "lyfk-beta status --help" in capsys.readouterr().err
    with pytest.raises(DeploymentControlError) as rejected:
        cli_commands.parse_cli_arguments(("--operator", "--bound-deployment-root", str(tmp_path / "other"), "status"))
    assert rejected.value.diagnostics[0].code == "INSTANCE_TARGET_MISMATCH"

    monkeypatch.setattr(
        cli_dependency_local_io, "validate_control_python_runtime",
        lambda _root: pytest.fail("实例材料缺失必须在执行环境核验和 handler 前拒绝"),
    )
    assert deployment_cli.main((*prefix, "status")) == 2
    assert "INSTANCE_BINDING_DRIFT" in capsys.readouterr().err

    release.instance_binding.unlink()
    with pytest.raises(DeploymentControlError) as rejected:
        cli_commands.parse_cli_arguments((*prefix, "status", "--help"))
    assert rejected.value.diagnostics[0].code == "INSTANCE_BINDING_DRIFT"


def test_operator_parent_help_is_derived_from_registered_leaf_summaries() -> None:
    """非叶路由也必须有可读说明，且说明由 catalog 子命令派生而不是维护第二份分组表。"""

    parser = cli_commands.build_operator_parser()
    operator_specs = tuple(spec for spec in cli_commands.COMMAND_SPECS if spec.operator_path)
    group_prefixes = sorted(
        {spec.operator_path[:depth] for spec in operator_specs for depth in range(1, len(spec.operator_path))}
    )

    for prefix in group_prefixes:
        current = parser
        for segment in prefix:
            subparsers = next(action for action in current._actions if isinstance(action, argparse._SubParsersAction))
            current = subparsers.choices[segment]
        summaries = tuple(
            spec.help.summary
            for spec in operator_specs
            if len(spec.operator_path) > len(prefix) and spec.operator_path[: len(prefix)] == prefix
        )
        assert current.description == "包含：" + "；".join(dict.fromkeys(summaries))


def test_operator_category_must_belong_to_the_shared_ordered_contract() -> None:
    """目录合同拒绝未知分类，不能被帮助和生成参考静默遗漏。"""

    status = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "status")
    invalid = dataclasses.replace(
        status,
        help=dataclasses.replace(status.help, category="未登记分类"),
    )

    with pytest.raises(RuntimeError, match="DeploymentCommandSpec 合同非法"):
        validate_command_specs((invalid,))


def test_command_argument_help_must_not_fall_back_to_placeholder_text() -> None:
    """目录合同拒绝缺失参数说明，不能形成低信息命令参考。"""

    status = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "status")
    invalid = dataclasses.replace(
        status,
        arguments=(dataclasses.replace(status.arguments[0], help=""),),
    )

    with pytest.raises(RuntimeError, match="DeploymentCommandSpec 合同非法"):
        validate_command_specs((invalid,))


def test_help_examples_derive_routes_and_distinguish_real_calls_from_templates() -> None:
    """示例不得重复登记 route，也不得把未替换现场值伪装成可直接运行命令。"""

    specs = validate_command_specs(cli_commands.COMMAND_SPECS)
    status = next(spec for spec in specs if spec.name == "status")
    plan = next(spec for spec in specs if spec.name == "plan")

    assert render_help_example(status, status.help.examples[0]) == "lyfk status"
    assert status.help.examples[0].kind is HelpExampleKind.DIRECT
    assert plan.help.examples[0].kind is HelpExampleKind.TEMPLATE
    assert plan.help.examples[0].note
    assert render_help_example(plan, plan.help.examples[0]).startswith("lyfk release plan --profile ")
    assert all(
        not example.arguments[:1] or example.arguments[0] not in {"lyfk", "python", "deploy.py"}
        for spec in specs
        for example in spec.help.examples
    )

    invalid = dataclasses.replace(
        status,
        help=dataclasses.replace(
            status.help,
            examples=(HelpExample(HelpExampleKind.DIRECT, ("--profile", "PROFILE")),),
        ),
    )
    with pytest.raises(RuntimeError, match="DeploymentCommandSpec 合同非法"):
        validate_command_specs((invalid,))


def test_help_example_validation_rejects_ambiguous_placeholders_and_runtime_kind_drift() -> None:
    """裸占位符和非枚举分类不得绕过结构化示例合同。"""

    status = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "status")
    invalid_examples = (
        HelpExample(HelpExampleKind.DIRECT, ("--profile", "PROFILE-PATH")),
        HelpExample(HelpExampleKind.DIRECT, ("--profile", "path with space")),
        HelpExample(HelpExampleKind.DIRECT, ("--profile", "profile;remove")),
        # 负向类型测试：用运行期字符串冒充枚举，验证动态构造也会失败关闭。
        dataclasses.replace(status.help.examples[0], kind="direct"),  # type: ignore[arg-type]
    )

    for example in invalid_examples:
        invalid = dataclasses.replace(
            status,
            help=dataclasses.replace(status.help, examples=(example,)),
        )
        with pytest.raises(RuntimeError, match="DeploymentCommandSpec 合同非法"):
            validate_command_specs((invalid,))

    lowercase_fake_path = dataclasses.replace(
        status,
        help=dataclasses.replace(
            status.help,
            examples=(HelpExample(HelpExampleKind.DIRECT, ("--profile", "production.env")),),
        ),
    )
    with pytest.raises(RuntimeError, match="DeploymentCommandSpec 合同非法"):
        validate_command_specs((lowercase_fake_path,))


def test_help_example_validation_accepts_typed_templates() -> None:
    """类型化占位符应使用参数合同的代表值验证，不把展示文本直接送入转换器。"""

    history = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "history")
    typed_template = dataclasses.replace(
        history,
        help=dataclasses.replace(
            history.help,
            examples=(
                HelpExample(
                    HelpExampleKind.TEMPLATE,
                    ("--limit", "<COUNT>"),
                    "从当前窗口大小取得正整数。",
                ),
            ),
        ),
    )
    assert validate_command_specs((typed_template,)) == (typed_template,)


def test_operator_leaf_help_is_chinese_and_exposes_dynamic_profile_default() -> None:
    """已安装查询应给出可复制命令，并说明何时才需要显式 Profile。"""

    parser = cli_commands.build_operator_parser()
    root_subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    status_help = root_subparsers.choices["status"].format_help()
    logs_help = root_subparsers.choices["logs"].format_help()

    assert status_help.startswith("用法: lyfk status")
    assert "选项:" in status_help
    assert "显示帮助并退出" in status_help
    assert "活动运维读取冻结配置" in status_help
    assert "可直接运行：lyfk status" in status_help
    assert "可直接运行：lyfk status --profile PROFILE" not in status_help
    assert "位置参数:" in logs_help
    assert "宿主工作台后端" in logs_help
    assert "普通查看默认 200" in logs_help
    assert "搜索时间窗" in "".join(logs_help.split())


def test_machine_cli_help_and_argument_errors_are_readable_without_echoing_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """机器命令的固定帮助骨架也供终端阅读，误用时不泄露原始参数。"""

    parser = cli_commands.build_parser()
    root_help = parser.format_help()
    root_subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    status_help = root_subparsers.choices["status"].format_help()
    assert root_help.startswith("用法:")
    assert "选项:" in root_help
    assert "显示帮助并退出" in status_help
    with pytest.raises(SystemExit) as captured:
        parser.parse_args(("status", "--unknown-private-path"))
    error = capsys.readouterr().err
    assert captured.value.code == 2
    assert "参数不符合当前命令要求" in error
    assert "--unknown-private-path" not in error


def test_generated_reference_preserves_choices_and_example_classification() -> None:
    """命令参考应从同一参数和示例合同生成，不得退回泛化位置参数或“安全”承诺。"""

    rendered = render_operator_cli_reference()

    logs_spec = _parse_operator("logs", "workbench").command_spec
    targets = next(arg.choices for arg in logs_spec.arguments if arg.dest == "service")
    assert "`lyfk logs {" + ",".join(targets) + "}" in rendered
    assert "- 调用示例：" in rendered
    assert "可直接运行：`lyfk status`" in rendered
    assert "替换现场值后运行：`lyfk release plan --profile <PROFILE_FILE>" in rendered
    assert "安全示例" not in rendered
    assert rendered.count("最多返回条数；可选；整数；默认 `20`") == 1
    assert "最多返回条数；默认 20；" not in rendered
    assert '"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" profile-import' in rendered
    assert "自动化调用（替换现场值）" in rendered
    assert "可直接运行：`python deploy/deploy.py" not in rendered


def test_operator_argument_errors_are_chinese_and_point_to_current_help(capsys: pytest.CaptureFixture[str]) -> None:
    """根命令、子命令组和叶命令的参数失败给出中文原因与对应帮助。"""
    parser = cli_commands.build_operator_parser()
    for arguments, expected in (
        (("evidence", "query"), "缺少必填参数：--trace-id"),
        (("logs", "wrong"), "参数 service 的值不受支持"),
        (("history", "--limit", "abc"), "参数 --limit 必须为整数"),
        (("status", "--profile"), "参数 --profile 缺少值"),
        (("logs", "all", "--follow=true"), "参数 --follow 不接受值；直接使用 --follow"),
        (("unknown",), "未知子命令"),
        (("evidence",), "缺少子命令"),
        (("evidence", "unknown"), "未知子命令"),
    ):
        with pytest.raises(SystemExit) as captured:
            parser.parse_args(arguments)
        error = capsys.readouterr().err
        assert captured.value.code == 2
        assert "参数错误：" in error and expected in error, arguments
        assert "查看当前命令帮助：" in error
        assert "the following arguments are required" not in error and "invalid choice" not in error


def test_unknown_leaf_option_points_to_the_selected_command_help(capsys: pytest.CaptureFixture[str]) -> None:
    """叶命令后的未知选项不得退回根帮助。"""

    parser = cli_commands.build_operator_parser()
    with pytest.raises(SystemExit) as captured:
        parser.parse_args(("status", "--unknown"))

    error = capsys.readouterr().err
    assert captured.value.code == 2
    assert error.startswith("用法: lyfk status ")
    assert "无法识别参数" in error
    assert "--unknown" not in error
    assert "查看当前命令帮助：lyfk status --help" in error


@pytest.mark.parametrize(
    "arguments",
    (
        ("status", "--pro", "profile.env"),
        ("logs", "all", "--ta", "1"),
        ("evidence", "summary", "--si", "1h"),
    ),
)
def test_operator_options_do_not_accept_unregistered_abbreviations(
    arguments: tuple[str, ...],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """拼写缩写不得静默扩大 Operator 参数面。"""

    with pytest.raises(SystemExit):
        cli_commands.build_operator_parser().parse_args(arguments)

    assert "无法识别参数" in capsys.readouterr().err


def test_machine_options_do_not_accept_unregistered_abbreviations() -> None:
    """canonical machine parser 与 Human parser 共用精确长选项边界。"""

    with pytest.raises(SystemExit):
        cli_commands.build_parser().parse_args(("status", "--pro", "profile.env"))


@pytest.mark.parametrize("arguments", (
    ("status", "--profile", "missing.profile"),
    ("support-bundle", "--profile", "missing.profile", "--output", "support.tar.gz"),
    ("backup", "prune", "--profile", "missing.profile"),
    ("deploy", "--profile", "missing.profile", "--source-root", str(ROOT)),
))
def test_invalid_profile_never_falls_back_to_a_different_instance(
    arguments: tuple[str, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式目标不可读时保留原错误，不能借宿主活动指针改选另一实例。"""
    calls: list[Path | None] = []
    def resolve(*, source_root: Path, profile_path: Path | None, deployment_root: Path | None) -> object:
        calls.append(profile_path)
        assert profile_path is not None
        assert deployment_root is None
        raise DeploymentControlError(
            Diagnostic("ENV_FILE_INVALID", "deployment profile", "env 文件不可用", "修复文件后重试")
        )

    monkeypatch.setattr(cli_dependency_operator_control, "resolve_operator_context", resolve)
    with pytest.raises(DeploymentControlError) as captured:
        cli_handlers._operator_context(_parse_operator(*arguments))
    assert len(calls) == 1
    assert captured.value.diagnostics[0].remediation == "修复文件后重试"
    assert not captured.value.human_locations


def test_required_profile_command_keeps_the_original_profile_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """计划、候选和实例选择保留读取器对显式 Profile 目录项的拒绝。"""
    profile = tmp_path / "profile.env"
    if os.name == "posix":
        original = tmp_path / "original.env"
        original.write_text("VALUE=1\n", encoding="utf-8")
        profile.symlink_to(original)
    arguments = ("--profile", str(profile), "--source-root", str(ROOT))
    plan = _parse_operator("release", "plan", *arguments)
    candidate = cli_commands.parse_cli_arguments(("candidate", *arguments))
    monkeypatch.setattr(
        cli_dependency_planning, "source_snapshot", lambda *_args: ("commit", "time", "tree", ()),
    )
    execution = _execution(StaticCommandRunner({}))
    for request in (plan, candidate):
        with pytest.raises(DeploymentControlError) as rejected:
            request.command_spec.handler(request, execution)
        assert rejected.value.diagnostics[0].code == "ENV_FILE_INVALID"
        assert rejected.value.human_locations == (profile.as_posix(),)
    with pytest.raises(DeploymentControlError) as rejected:
        cli_dependency_operator_control.resolve_operator_selection(source_root=ROOT, profile_path=profile)
    assert rejected.value.diagnostics[0].code == "ENV_FILE_INVALID"


def test_status_human_advisories_bind_duplicate_codes_by_component_and_preserve_uncertainty() -> None:
    """相同原因码按组件关联，人工状态复用同次 doctor 的未知结论与失败等级。"""

    samples = (
        ("registration", "registration", "ACTIVE_RELEASE_UNAVAILABLE", "当前没有活动 release 登记"),
        ("installation_assets", "installation-assets", "ACTIVE_RELEASE_UNAVAILABLE",
         "尚无已安装应用"),
        ("systemd", "systemd", "SYSTEMD_STATUS_UNAVAILABLE",
         "无法取得登记 systemd 单元状态，当前不能证明单元活动或异常"),
        ("certificate", "certificate", "CERTIFICATE_STATUS_UNAVAILABLE",
         "TLS 材料状态采集失败，当前不能断言证书本身已失效"),
    )
    status = {"issues": [{"component": component, "code": code} for component, _name, code, _summary in samples]}
    diagnosis = {"checks": [
        {"name": name, "code": code, "severity": "failed", "summary": summary}
        for _component, name, code, summary in samples
    ]}

    advisories = cli_handlers._human_status_issue_advisories(status, diagnosis)
    by_component = {str(item["component"]): item for item in advisories}
    for component, _name, code, summary in samples:
        assert by_component[component]["code"] == code
        assert by_component[component]["summary"] == summary
        assert by_component[component]["severity"] == "failed"


def test_status_human_advisory_never_borrows_a_different_doctor_code() -> None:
    """同组件只有一条 doctor check 也不得把不同原因码误述为同一已确认故障。"""

    advisories = cli_handlers._human_status_issue_advisories(
        {"issues": [{"component": "systemd", "code": "SYSTEMD_STATE_INVALID"}]},
        {
            "checks": [
                {
                    "name": "systemd",
                    "code": "SYSTEMD_UNHEALTHY",
                    "severity": "failed",
                    "summary": "登记边缘单元未全部活动",
                }
            ]
        },
    )

    assert advisories[0]["severity"] == "warning"
    assert "不能把它扩大为已确认故障" in str(advisories[0]["summary"])
    assert "登记边缘单元未全部活动" not in str(advisories[0]["summary"])


def test_status_human_advisories_preserve_each_issue_code_for_multi_issue_components() -> None:
    """同一组件的多条问题必须各自保留原因码和专用处置。"""

    advisories = cli_handlers._human_status_issue_advisories(
        {
            "builder": {"code": "PROJECT_BUILDER_DRIFT"},
            "issues": [
                {"component": "builder", "code": "PROJECT_BUILDER_DRIFT"},
                {"component": "builder", "code": "UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT"},
            ],
        },
        {
            "checks": [
                {
                    "name": "project-builder",
                    "code": "PROJECT_BUILDER_DRIFT",
                    "severity": "warning",
                    "summary": "项目 builder 身份或容量证据漂移",
                },
                {
                    "name": "unmanaged-default-builder-cache",
                    "code": "UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT",
                    "severity": "warning",
                    "summary": "默认 builder 存在非受管缓存，项目不会自动清理",
                },
            ]
        },
    )

    assert [item["code"] for item in advisories] == [
        "PROJECT_BUILDER_DRIFT",
        "UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT",
    ]
    assert "不会自动清理" in str(advisories[1]["summary"])


def test_all_typed_operational_warnings_have_human_meaning_and_safe_action() -> None:
    """每个 run journal 告警都应共享稳定含义与非破坏性处置，而不是只显示裸码。"""

    advisories = cli_handlers._human_operational_warning_advisories(
        {"operational_warning_codes": [warning.value for warning in OperationalWarningCode]}
    )

    assert len(advisories) == len(OperationalWarningCode)
    assert all(item["summary"] and item["remediation"] for item in advisories)
    warning = next(
        item for item in advisories if item["code"] == OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION.value
    )
    assert "提交点" in warning["summary"]
    assert "不要" in warning["remediation"]
    assert warning["source"] == "run_journal"


def test_run_journal_warning_decoder_rejects_unknown_and_status_derived_codes() -> None:
    """持久边界只能接收登记的 journal 告警，不能靠大写形状冒充语义身份。"""

    decoded = decode_journal_operational_warnings([OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION.value])
    assert decoded == (OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION,)
    assert decode_journal_operational_warnings(None) == ()

    with pytest.raises(ValueError):
        decode_journal_operational_warnings(["RUN_JOURNAL_DRIFT"])
    with pytest.raises(ValueError):
        decode_journal_operational_warnings(["BUSINESS_INTEGRATION_BINDING_UNAVAILABLE"])
    with pytest.raises(ValueError):
        decode_journal_operational_warnings(
            [
                OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION.value,
                OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION.value,
            ]
        )


def test_machine_document_output_never_serializes_human_context() -> None:
    """Human 定位信息只属于终端 sidecar，不得进入 canonical machine stdout。"""

    status_spec = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "status")
    document = {"schema": operator.STATUS_SCHEMA, "machine": "stable"}
    stream = io.StringIO()

    exit_code = deployment_cli._write_document_result(
        CliDocumentResult(
            operator.STATUS_SCHEMA,
            document,
            {"profile_path": "/private/profile.env", "issue_advisories": ({"secret": "never"},)},
        ),
        spec=status_spec,
        operator_mode=False,
        stream=stream,
    )

    assert exit_code == 0
    assert json.loads(stream.getvalue()) == document
    assert "profile" not in stream.getvalue()


def test_support_bundle_handler_records_the_actual_created_path_for_human_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支持包 handler 应把规范绝对落点交给 Human Presenter，机器回执保持原合同。"""

    requested = tmp_path / "support" / "bundle.tar.gz"
    observed: list[Path] = []
    monkeypatch.setattr(cli_handlers, "_operator_context", lambda _args: object())

    def create_bundle(_context: object, *, output: Path, **_kwargs: object) -> Mapping[str, object]:
        observed.append(output)
        return {"schema": operator.SUPPORT_BUNDLE_SCHEMA, "created": True}

    monkeypatch.setattr(cli_dependency_operator_control, "support_bundle", create_bundle)
    result = cli_handlers._handle_support_bundle(
        argparse.Namespace(
            output=requested,
            trace_id=None,
            since="24h",
            until=None,
        ),
        _execution(StaticCommandRunner({})),
    )

    assert observed == [requested]
    assert result.document == {"schema": operator.SUPPORT_BUNDLE_SCHEMA, "created": True}
    assert result.human_context == {"output_path": str(requested)}


def test_operator_contract_probe_is_side_effect_free_and_exact(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装器隐藏探针必须在解析和运行控制命令前返回精确协议标识。"""

    monkeypatch.setattr(
        cli_commands,
        "parse_cli_arguments",
        lambda _argv: pytest.fail("合同探针不得进入人工命令解析或执行"),
    )

    assert deployment_cli.main(("--operator", "--contract-probe")) == 0
    captured = capsys.readouterr()
    assert captured.out == "lyraflockOperatorEntry/v1\n"
    assert captured.err == ""


def test_install_summary_never_exposes_private_state_or_files() -> None:
    """部署命令只返回状态摘要，凭据和存储位置仅供本机管理进程使用。"""
    summary = cli_handlers._deployment_run_summary({
        "status": "promoted",
        "promotion_completed_phases": ["production_preflight_passed"],
        "install_storage_binding": {"binding_path": "/private/binding", "instance_ref": "private"},
        "image_ids": {"backend": "sha256:private"},
        "candidate_credentials": {"path": "/private/files"},
    })
    assert summary == {"status": "promoted", "promotion_completed_phases": ["production_preflight_passed"]}


def test_operator_routes_resolve_existing_command_specs_in_operator_mode() -> None:
    """同一人工入口解析每个登记路由，保留必填参数与命令处理器的绑定。"""
    parser = cli_commands.build_operator_parser()
    for spec in cli_commands.COMMAND_SPECS:
        if spec.operator_path:
            parsed = parser.parse_args(_operator_invocation(spec))
            assert parsed.command_spec is spec and parsed.operator_mode, spec.name


def test_operator_routes_preserve_leaf_arguments_and_reject_status_schema() -> None:
    """叶命令参数原样进入同一 handler，人工 status 不接受非当前 Schema 参数。"""

    logs = _parse_operator(
        "logs",
        "all",
        "--profile",
        "profile.env",
        "--tail",
        "321",
        "--since",
        "15m",
        "--follow",
        "--trace-id",
        "trace-one",
    )
    assert logs.service == "all"
    assert logs.profile == Path("profile.env")
    assert logs.tail == 321
    assert logs.since == "15m"
    assert logs.follow is True
    assert logs.trace_id == "trace-one"

    status = _parse_operator("status", "--profile", "profile.env")
    assert not hasattr(status, "schema")
    with pytest.raises(SystemExit) as unsupported_schema:
        _parse_operator("status", "--schema", "v1")
    assert unsupported_schema.value.code == 2


def test_log_cli_targets_follow_service_role_contract_and_keep_all_as_aggregate() -> None:
    """日志目标包括容器与宿主工作台，all 聚合已登记的容器角色。"""

    parser = cli_commands.build_operator_parser()
    for target in (*DEPLOYMENT_SERVICE_ROLES, "all", "workbench"):
        assert parser.parse_args(("logs", target)).service == target
    assert operator.roles_for_log_target("all") == DEPLOYMENT_SERVICE_ROLES


def test_flat_machine_interface_is_canonical_json_and_current_status_contract() -> None:
    """未使用 Operator 标记时保持 flat canonical 命令且不暴露格式或 Schema 选择。"""

    parsed = cli_commands.parse_cli_arguments(("status", "--profile", "profile.env"))

    assert parsed.command_spec.name == "status"
    assert parsed.operator_mode is False
    assert not hasattr(parsed, "output_format")
    assert not hasattr(parsed, "schema")
    with pytest.raises(SystemExit):
        cli_commands.parse_cli_arguments(("status", "--profile", "profile.env", "--schema", "v1"))
    assert parsed.profile == Path("profile.env")
    with pytest.raises(SystemExit):
        cli_commands.parse_cli_arguments(("--format", "human", "status"))


def test_deployment_commands_parse_without_credentials() -> None:
    """部署、诊断和恢复命令各自只接受所需运行材料。"""

    assert _parse_operator("doctor").command_spec.name == "doctor"
    assert _parse_operator("deploy", "--source-root", "source").command_spec.name == "deploy"
    assert cli_commands.parse_cli_arguments(("promote", "--plan", "plan.json")).command_spec.name == "promote"
    with pytest.raises(SystemExit):
        cli_commands.parse_cli_arguments(("rollback", "--plan", "plan.json"))
    with pytest.raises(SystemExit):
        _parse_operator("rollback", "--plan", "plan.json")


@pytest.mark.parametrize("option", ("--url", "--ca-file", "--bearer", "--plan"))
def test_removed_external_verification_command_is_unavailable(option: str) -> None:
    """命令解析层拒绝已删除入口和会话绑定文件。"""
    with pytest.raises(SystemExit) as rejected:
        _parse_operator(
            "integration",
            "verify-business",
            "--session-binding-file",
            "binding.json",
            option,
            "unexpected",
        )
    assert rejected.value.code == 2


def test_candidate_abort_uses_independent_confirmation_and_no_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消入口仅接受登记 plan，并把独立确认传给精确清理事务。"""

    plan_path = tmp_path / "plan.json"
    parsed = cli_commands.parse_cli_arguments(("candidate-abort", "--plan", str(plan_path)))
    confirmation = "ABORT_CANDIDATE_" + "a" * 32
    monkeypatch.setenv(DEPLOYMENT_CONFIRMATION_ENVIRONMENT, confirmation)
    observed: list[dict[str, object]] = []

    def abort_candidate(*args: object, **kwargs: object) -> dict[str, str]:
        observed.append({"args": args, **kwargs})
        return {"status": "cancelled_candidate_cleaned"}

    runner = StaticCommandRunner({})
    execution = _execution(runner, _RecordingInteraction(operator_mode=False))
    with monkeypatch.context() as context:
        context.setattr(cli_dependency_state_store, "load_registered_run",
                        lambda _path: ({"plan_id": "a" * 32}, object(), object()))
        context.setattr(cli_dependency_candidate, "abort_candidate", abort_candidate)
        result = cli_handlers._handle_candidate_abort(parsed, execution)

    assert result.contract_id == RUN_SCHEMA
    assert result.document == {"status": "cancelled_candidate_cleaned"}
    assert observed == [
        {
            "args": (plan_path.resolve(),),
            "runner": runner,
            "confirmation_prefix": "ABORT_CANDIDATE_",
            "confirmation": confirmation,
        }
    ]
    layout = DeploymentLayout(tmp_path / "deployment")
    if os.name == "posix":
        original = layout.plan_file("a" * 32)
        original.parent.mkdir(parents=True)
        original.write_text("{}", encoding="utf-8")
        plan_path.symlink_to(original)
    for command in ("candidate-abort", "promote"):
        request = cli_commands.parse_cli_arguments((command, "--plan", str(plan_path)))
        with pytest.raises(DeploymentControlError) as rejected:
            request.command_spec.handler(request, execution)
        assert rejected.value.diagnostics[0].code == "JSON_INPUT_INVALID"
        assert rejected.value.human_locations == (plan_path.as_posix(),)
    with pytest.raises(DeploymentControlError) as rejected:
        cli_dependency_operator_control.require_bound_instance_target(
            parsed, bound_root=layout.root,
        )
    assert rejected.value.diagnostics[0].code == "INSTANCE_TARGET_MISMATCH"


def test_candidate_lifecycle_commands_have_closed_public_machine_contracts() -> None:
    """候选、晋升与恢复机器入口保留，人工入口只暴露允许的恢复动作。"""

    specs = {spec.name: spec for spec in cli_commands.COMMAND_SPECS}
    candidate = specs["candidate"]
    abort = specs["candidate-abort"]
    promote = specs["promote"]
    assert "rollback" not in specs

    assert candidate.effect is DeploymentCommandEffect.CANDIDATE
    assert abort.effect is DeploymentCommandEffect.CANDIDATE
    assert promote.effect is DeploymentCommandEffect.PRODUCTION
    assert candidate.confirmation_prefix == "APPLY_CANDIDATE_"
    assert abort.confirmation_prefix == "ABORT_CANDIDATE_"
    assert candidate.operator_path == promote.operator_path == ()
    assert abort.operator_path == ("candidate-abort",)

    parsed_candidate = cli_commands.parse_cli_arguments(
        ("candidate", "--profile", "profile.env", "--source-root", "source")
    )
    parsed_promote = cli_commands.parse_cli_arguments(("promote", "--plan", "plan.json"))
    parsed_abort = cli_commands.parse_cli_arguments(("candidate-abort", "--plan", "plan.json"))

    assert parsed_candidate.command_spec is candidate
    assert vars(parsed_candidate).keys() >= {"profile", "source_root"}
    assert parsed_promote.command_spec is promote
    assert parsed_abort.command_spec is abort
    assert vars(parsed_abort).keys() >= {"plan"}


def test_prebuilt_plan_and_candidate_preview_keep_the_package_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """包管理器接管后，规划与候选入口的预览和最终输出保留包计划身份。"""

    monkeypatch.setattr(
        "deploy.control_plane.management_runtime.handoff_package_manager", lambda *_args, **_kwargs: None,
    )
    plan = {"schema": PACKAGE_PLAN_SCHEMA, "plan_id": "a" * 32}
    planned = SimpleNamespace(plan=plan)

    def plan_input(**values: object) -> SimpleNamespace:
        assert values["package_input"] is True
        assert values["source_root"] == tmp_path
        return planned

    monkeypatch.setattr(cli_dependency_planning, "build_plan", plan_input)
    monkeypatch.setattr(cli_dependency_promotion, "resolve_candidate_plan_context", plan_input)

    def execute(**values: object) -> dict[str, str]:
        assert values["planned_context"] is planned
        assert values["confirmation"] == "APPLY_CANDIDATE_" + plan["plan_id"]
        return {"schema": RUN_SCHEMA, "status": "candidate_passed"}

    monkeypatch.setattr(cli_dependency_candidate, "execute_candidate", execute)
    monkeypatch.delenv(DEPLOYMENT_CONFIRMATION_ENVIRONMENT, raising=False)
    arguments = ("--profile", str(tmp_path / "profile.env"), "--source-root", str(tmp_path), "--package")
    parsed = _parse_operator("release", "plan", *arguments)
    result = cli_handlers._handle_plan(parsed, _execution(StaticCommandRunner({})))
    output = io.StringIO()
    assert deployment_cli._write_document_result(result, spec=parsed.command_spec,
                                                  operator_mode=False, stream=output) == 0
    assert json.loads(output.getvalue())["schema"] == PACKAGE_PLAN_SCHEMA
    parsed = cli_commands.parse_cli_arguments(("candidate", *arguments))
    interaction = _RecordingInteraction(operator_mode=False)
    result = cli_handlers._handle_candidate(parsed, _execution(StaticCommandRunner({}), interaction))
    assert result.document["status"] == "candidate_passed"
    assert [item.contract_id for item in interaction.previews] == [PACKAGE_PLAN_SCHEMA]


@pytest.mark.parametrize("changed_profile", (False, True))
@pytest.mark.parametrize(
    "resume_status", (None, "running", "failed", "failed_candidate_cleaned", "candidate_cleanup_failed"),
)
def test_deploy_uses_one_promotion_confirmation_after_candidate_self_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_profile: bool,
    resume_status: str | None,
) -> None:
    """新建与中断候选使用本次解析的上下文完成自检，只在 promote 前确认一次。"""

    plan_id = "a" * 32
    layout = DeploymentLayout((tmp_path / "deployment").resolve())
    plan = {
        "plan_id": plan_id,
        "deployment_kind": "install",
        "release": {"release_id": "release-one"},
        "cutover": {},
        "observation": {},
        "cleanup": {},
        "build": {"builder": {}},
    }
    preview = SimpleNamespace(plan=plan, deployment_layout=layout)
    existing = {"schema": "lyraflockDeploymentRun/v4", "plan_id": plan_id, "status": resume_status}
    context = SimpleNamespace(
        profile_path=(tmp_path / "profile.env").resolve(),
        profile={},
        deployment_layout=layout,
        instance_root=(tmp_path / "instance").resolve(),
        active_release=None,
    )
    requested_path = tmp_path / "requested.env" if changed_profile else context.profile_path
    requested_profile = {"DEPLOY_COMMAND_NAME": "lyfk-new"} if changed_profile else context.profile
    parsed = _parse_operator(
        "deploy",
        "--profile",
        str(requested_path),
        "--source-root",
        str(tmp_path),
    )
    calls: list[tuple[str, object]] = []
    resume_queries: list[object] = []

    monkeypatch.setattr(
        cli_dependency_operator_control, "resolve_operator_context",
        lambda **_kwargs: pytest.fail("显式部署请求不应依赖活动 Profile 的运维上下文"),
    )
    monkeypatch.setattr(
        cli_dependency_operator_control, "resolve_operator_selection",
        lambda **_kwargs: (layout, requested_path, requested_profile),
    )

    def resume(*_args: object, **kwargs: object) -> tuple[Mapping[str, object], Mapping[str, object]] | None:
        assert kwargs["profile"] == requested_profile
        resume_queries.append(kwargs)
        return None if resume_status is None else (plan, existing)

    def build(**kwargs: object) -> SimpleNamespace:
        assert resume_status is None
        assert kwargs["profile_path"] == requested_path
        return preview

    def registered_context(selected_plan: object, selected_layout: object) -> SimpleNamespace:
        assert resume_status is not None
        assert selected_plan is plan
        assert selected_layout is layout
        return preview

    monkeypatch.setattr(cli_dependency_promotion, "find_resumable_deployment_plan", resume)
    monkeypatch.setattr(cli_dependency_planning, "build_plan", build)
    monkeypatch.setattr(cli_dependency_candidate, "_registered_candidate_context", registered_context)
    monkeypatch.setattr(cli_dependency_state_store, "load_registered_run", lambda _path: (plan, layout, existing))

    def execute_candidate(**kwargs: object) -> dict[str, object]:
        assert kwargs["profile_path"] == requested_path
        assert kwargs["planned_context"] is preview
        calls.append(("candidate", kwargs))
        return {"status": "candidate_passed"}

    monkeypatch.setattr(cli_dependency_candidate, "execute_candidate", execute_candidate)

    def prepare_promotion(*_args: object, **kwargs: object) -> dict[str, str]:
        calls.append(("readiness", kwargs))
        return {"status": "ready"}

    monkeypatch.setattr(cli_dependency_promotion, "prepare_registered_promotion", prepare_promotion)

    def promote(*_args: object, **kwargs: object) -> dict[str, str]:
        calls.append(("promote", kwargs))
        return {"schema": "lyraflockDeploymentRun/v4", "plan_id": plan_id, "status": "promoted"}

    monkeypatch.setattr(cli_dependency_promotion, "promote_registered_plan", promote)

    runner = StaticCommandRunner({})
    interaction = _RecordingInteraction()
    result = cli_handlers._handle_deploy(parsed, _execution(runner, interaction))

    assert result.document["status"] == "promoted"
    assert len(resume_queries) == 1
    assert [name for name, _value in calls] == ["candidate", "readiness", "promote"]
    candidate_call = calls[0][1]
    assert isinstance(candidate_call, dict)
    assert candidate_call["require_confirmation"] is False
    assert candidate_call["confirmation"] is None
    assert interaction.confirmations == [(f"PROMOTE_{plan_id}", None)]
    assert [preview.contract_id for preview in interaction.previews] == [
        RELEASE_SUMMARY_SCHEMA,
        RELEASE_SUMMARY_SCHEMA,
        RELEASE_SUMMARY_SCHEMA,
    ]
    assert all("backup_reference" not in preview.document for preview in interaction.previews)
    promote_call = calls[2][1]
    assert isinstance(promote_call, dict)
    assert promote_call["confirmation"] == f"PROMOTE_{plan_id}"


@pytest.mark.parametrize(
    "capabilities",
    (
        TerminalCapabilities(False, True, True),
        TerminalCapabilities(True, False, True),
    ),
)
def test_deploy_fails_without_input_or_error_tty_before_runtime_loading(
    capabilities: TerminalCapabilities,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """deploy 缺失输入或预览 TTY 时必须先于策略加载和 handler 失败关闭。"""

    monkeypatch.setattr(
        deployment_cli,
        "terminal_capabilities",
        lambda: capabilities,
    )
    monkeypatch.setattr(
        cli_dependency_local_io,
        "validate_control_python_runtime",
        lambda _root: pytest.fail("无完整交互终端不得加载运行策略"),
    )

    assert deployment_cli.main(("--operator", "deploy", "--source-root", str(tmp_path))) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "INTERACTIVE_TERMINAL_REQUIRED" in captured.err


@pytest.mark.parametrize("status", (
    "promoting", "committed_needs_attention",
    "rollback_failed_after_failed_promote", "rollback_failed_after_interrupted_promote",
))
@pytest.mark.parametrize("command", ("deploy", "promote"))
def test_deploy_resumes_forward_journal_without_candidate_or_reconfirmation(
    status: str,
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式事务恢复态直接续跑原 journal，不重建 candidate 或再次请求确认。"""

    plan_id = "b" * 32
    layout = DeploymentLayout((tmp_path / "deployment").resolve())
    plan = {
        "plan_id": plan_id,
        "deployment_kind": "install",
        "release": {"release_id": "release-two"},
        "cutover": {},
        "observation": {},
        "cleanup": {},
        "build": {"builder": {}},
    }
    existing = {"schema": "lyraflockDeploymentRun/v4", "plan_id": plan_id, "status": status}
    context = SimpleNamespace(
        profile_path=(tmp_path / "profile.env").resolve(),
        profile={},
        deployment_layout=layout,
        instance_root=(tmp_path / "instance").resolve(),
        active_release=None,
    )
    parsed = (
        _parse_operator("deploy", "--profile", str(context.profile_path))
        if command == "deploy"
        else cli_commands.parse_cli_arguments(("promote", "--plan", str(layout.plan_file(plan_id))))
    )
    if command == "deploy" and status == "promoting":
        from deploy.control_plane import management_runtime, preparation

        identifier = "d" * 64
        prepared = SimpleNamespace(deployment_layout=layout, profile_path=context.profile_path,
                                   package_root=tmp_path / "package", resources_ready=False)
        parsed = _parse_operator("deploy", "--deployment-root", str(layout.root), "--preparation", identifier)
        monkeypatch.setattr(preparation, "load_package_preparation", lambda *_args: prepared)
        monkeypatch.setattr(management_runtime, "handoff_package_manager", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(preparation, "resume_package_preparation", lambda *_args: pytest.fail(
            "原正式事务恢复不重新准备或扫描外部资源",
        ))

    monkeypatch.setattr(
        cli_dependency_operator_control, "resolve_operator_context",
        lambda **_kwargs: pytest.fail("显式恢复请求不应先读取活动 Profile"),
    )
    monkeypatch.setattr(
        cli_dependency_operator_control, "resolve_operator_selection",
        lambda **_kwargs: (layout, context.profile_path, context.profile),
    )
    monkeypatch.setattr(
        cli_dependency_promotion,
        "find_resumable_deployment_plan",
        lambda *_args, **_kwargs: (plan, existing),
    )
    monkeypatch.setattr(
        cli_dependency_state_store,
        "load_registered_run",
        lambda _path: (plan, layout, existing),
    )
    monkeypatch.setattr(
        cli_dependency_candidate,
        "execute_candidate",
        lambda **_kwargs: pytest.fail("恢复态不得重建 candidate"),
    )
    monkeypatch.setattr(
        cli_dependency_promotion,
        "prepare_registered_promotion",
        lambda *_args, **_kwargs: pytest.fail("恢复态不得重建 readiness"),
    )
    observed: list[dict[str, object]] = []

    def resume_promotion(*_args: object, **kwargs: object) -> dict[str, str]:
        observed.append(kwargs)
        return {"schema": "lyraflockDeploymentRun/v4", "plan_id": plan_id, "status": "promoted"}

    monkeypatch.setattr(cli_dependency_promotion, "promote_registered_plan", resume_promotion)

    runner = StaticCommandRunner({})
    interaction = _RecordingInteraction()
    result = parsed.command_spec.handler(parsed, _execution(runner, interaction))

    assert result.document["status"] == "promoted"
    if command == "deploy":
        summary = result.document["release_summary"]
        assert summary["candidate"]["status"] == "previously_passed"
        assert summary["prerequisites"]["status"] == "recovery"
        assert summary["promotion_readiness"]["status"] == "recovery_required"
    assert interaction.confirmations == []
    assert len(observed) == 1
    assert observed[0] == {
        "runner": runner,
        "confirmation_prefix": "PROMOTE_",
        "confirmation": None,
    }


def test_deploy_returns_promoted_journal_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一键部署幂等返回终态；显式 promote 仍按登记合同确认后进入控制器。"""

    plan_id = "c" * 32
    layout = DeploymentLayout((tmp_path / "deployment").resolve())
    plan = {
        "plan_id": plan_id,
        "deployment_kind": "install",
        "release": {"release_id": "release-three"},
        "cutover": {},
        "observation": {},
        "cleanup": {},
        "build": {"builder": {}},
    }
    existing = {"schema": "lyraflockDeploymentRun/v4", "plan_id": plan_id, "status": "promoted"}
    context = SimpleNamespace(
        profile_path=(tmp_path / "profile.env").resolve(),
        profile={},
        deployment_layout=layout,
        instance_root=(tmp_path / "instance").resolve(),
        active_release=None,
    )
    parsed = _parse_operator("deploy", "--profile", str(context.profile_path))
    terminal_checks: list[tuple[object, object, object]] = []

    monkeypatch.setattr(
        cli_dependency_operator_control, "resolve_operator_context",
        lambda **_kwargs: pytest.fail("显式部署幂等查询不应先读取活动 Profile"),
    )
    monkeypatch.setattr(
        cli_dependency_operator_control, "resolve_operator_selection",
        lambda **_kwargs: (layout, context.profile_path, context.profile),
    )
    monkeypatch.setattr(
        cli_dependency_promotion,
        "find_resumable_deployment_plan",
        lambda *_args, **_kwargs: (plan, existing),
    )
    monkeypatch.setattr(cli_dependency_state_store, "load_registered_run", lambda _path: (plan, layout, existing))
    monkeypatch.setattr(
        cli_dependency_promotion,
        "require_registered_terminal_run",
        lambda journal, selected_plan, *, expected_status: terminal_checks.append(
            (journal, selected_plan, expected_status)
        ),
    )
    monkeypatch.setattr(
        cli_dependency_candidate,
        "execute_candidate",
        lambda **_kwargs: pytest.fail("promoted 终态不得重建 candidate"),
    )
    monkeypatch.setattr(
        cli_dependency_promotion,
        "promote_registered_plan",
        lambda *_args, **_kwargs: pytest.fail("promoted 终态不得再次 promote"),
    )

    result = cli_handlers._handle_deploy(parsed, _execution(StaticCommandRunner({})))

    assert result.document["status"] == "promoted"
    assert len(terminal_checks) == 1
    assert terminal_checks[0][0] is existing and terminal_checks[0][1] is plan
    assert terminal_checks[0][2] is DeploymentRunStatus.PROMOTED

    confirmations: list[object] = []

    def promote(*_args: object, **kwargs: object) -> Mapping[str, object]:
        confirmations.append(kwargs["confirmation"])
        return existing

    monkeypatch.setattr(cli_dependency_promotion, "promote_registered_plan", promote)
    interaction = _RecordingInteraction()
    parsed_promote = cli_commands.parse_cli_arguments(("promote", "--plan", str(layout.plan_file(plan_id))))
    cli_handlers._handle_promote(parsed_promote, _execution(StaticCommandRunner({}), interaction))
    assert interaction.confirmations == [(f"PROMOTE_{plan_id}", None)]
    assert confirmations == [f"PROMOTE_{plan_id}"]


def test_command_timeout_policy_is_registered_and_passed_to_runner(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """查询与事务分别使用 60 秒和 1800 秒上限，main 按命令登记构造执行器。"""

    for spec in cli_commands.COMMAND_SPECS:
        assert (
            DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS
            if spec.execution.timeout_class is CliTimeoutClass.EXTENDED
            else DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS
        ) in {60, 1800}

    observed: list[int] = []

    class CapturingRunner:
        """只记录 main 传入的命令级超时。"""

        def __init__(
            self,
            *,
            control_environment: Mapping[str, str],
            command_timeout_seconds: int,
            progress_reporter: object | None = None,
        ) -> None:
            observed.append(command_timeout_seconds)
            assert control_environment == TEST_CONTROL_ENVIRONMENT
            assert progress_reporter is None

    def result_handler(args: argparse.Namespace, context: CliExecutionContext) -> CliDocumentResult:
        assert context.runner is context.runner
        contract_id = args.command_spec.output.contract_ids[0]
        return CliDocumentResult(
            contract_id,
            {"schema": contract_id, "status": "ok"},
        )

    selected = {"status", "candidate"}
    replacement = tuple(
        dataclasses.replace(spec, handler=result_handler) if spec.name in selected else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "SubprocessCommandRunner", CapturingRunner)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(cli_dependency_local_io, "require_linux_root_host", lambda: None)

    assert deployment_cli.main(("status",)) == 0
    assert deployment_cli.main(("candidate", "--profile", "profile.env", "--source-root", "source")) == 0
    assert observed == [
        DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
        DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
    ]
    capsys.readouterr()


def test_static_catalog_queries_skip_host_policy_but_candidate_requires_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """真实目录可独立读取；候选入口仍在进入规划或资源变更前拒绝非法宿主策略。"""

    relative = Path("contracts/tools/model_catalog.json")
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_bytes((ROOT / relative).read_bytes())
    monkeypatch.setattr(deployment_cli, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(cli_handlers, "REPOSITORY_ROOT", tmp_path)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(
        cli_dependency_local_io, "SubprocessCommandRunner",
        lambda **_kwargs: pytest.fail("目录读取或非法策略不得构造外部执行器"),
    )
    assert deployment_cli.main(("tools-list",)) == 0
    listed_output = capsys.readouterr()
    assert not listed_output.err
    listed = json.loads(listed_output.out)
    export = tmp_path / "catalog-export.json"
    export.write_text(listed_output.out, encoding="utf-8")

    policy = tmp_path / "deploy/runtime-policy.json"
    policy.parent.mkdir()
    policy.write_text("{}", encoding="utf-8")
    reference = listed["tools"][0]["tool_ref"]
    assert deployment_cli.main(("tools-describe", reference)) == 0
    described_output = capsys.readouterr()
    assert not described_output.err
    described = json.loads(described_output.out)
    assert described["tool"] == listed["tools"][0]
    assert described["definition_hash"] == listed["definition_hash"]
    assert deployment_cli.main(("tools-diff", "--from", str(export), "--to", str(export))) == 0
    compared_output = capsys.readouterr()
    assert not compared_output.err
    compared = json.loads(compared_output.out)
    assert compared["changes"] == []
    assert compared["from_hash"] == compared["to_hash"] == listed["definition_hash"]

    monkeypatch.setattr(cli_dependency_local_io, "require_linux_root_host", lambda: None)
    monkeypatch.setattr(
        cli_dependency_promotion, "resolve_candidate_plan_context",
        lambda **_kwargs: pytest.fail("非法策略不得进入候选规划或执行"),
    )
    assert deployment_cli.main((
        "candidate", "--profile", str(tmp_path / "profile.env"), "--source-root", str(tmp_path),
    )) == 2
    rejected = capsys.readouterr()
    assert not rejected.out
    assert json.loads(rejected.err)["issues"][0]["code"] == "RUNTIME_POLICY_INVALID"


def test_log_stream_flushes_every_event_at_cli_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """机器 JSON 日志也必须逐事件 flush，不能在 lyfk 管道或重定向时重新形成缓冲。"""

    class RecordingOutput:
        """同时提供文本流与 ``buffer`` 写入接口，并记录每次显式 flush。"""

        def __init__(self) -> None:
            self.buffer = self
            self.writes: list[str | bytes] = []
            self.flush_count = 0

        def write(self, value: str | bytes) -> int:
            self.writes.append(value)
            return len(value)

        def flush(self) -> None:
            self.flush_count += 1

    def log_handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        return CliStreamResult(
            operator.LOG_EVENT_SCHEMA,
            iter(
                (
                    {"schema": operator.LOG_EVENT_SCHEMA, "event": 1},
                    {"schema": operator.LOG_EVENT_SCHEMA, "event": 2},
                )
            ),
        )

    replacement = tuple(
        dataclasses.replace(spec, handler=log_handler) if spec.name == "logs" else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    output = RecordingOutput()
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(
        cli_dependency_local_io,
        "SubprocessCommandRunner",
        lambda **_kwargs: object(),
    )
    monkeypatch.setattr(
        cli_dependency_local_io,
        "validate_control_python_runtime",
        lambda _root: None,
    )
    monkeypatch.setattr(sys, "stdout", output)

    assert deployment_cli.main(("logs", "backend", "--color", "always")) == 0
    assert output.flush_count == 2
    assert output.writes == [
        canonical_json_bytes({"schema": operator.LOG_EVENT_SCHEMA, "event": 1}) + b"\n",
        canonical_json_bytes({"schema": operator.LOG_EVENT_SCHEMA, "event": 2}) + b"\n",
    ]
    assert all(b"\x1b" not in value for value in output.writes if isinstance(value, bytes))
    assert [json.loads(value) for value in output.writes if isinstance(value, bytes)] == [
        {"schema": operator.LOG_EVENT_SCHEMA, "event": 1},
        {"schema": operator.LOG_EVENT_SCHEMA, "event": 2},
    ]


def test_logs_color_option_defaults_to_auto_for_human_and_machine_routes() -> None:
    """人工与机器日志入口在未指定时均使用 auto 颜色策略。"""

    operator_args = _parse_operator("logs", "backend")
    machine_args = cli_commands.parse_cli_arguments(("logs", "backend"))

    assert operator_args.color == "auto"
    assert machine_args.color == "auto"


def test_operator_log_stream_uses_compact_human_projection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """lyfk 默认日志输出必须是一事件一行的部署时区人工视图。"""

    document = {
        "schema": operator.LOG_EVENT_SCHEMA,
        "release_id": "release-b",
        "service": "backend",
        "docker_timestamp": "2026-08-03T06:25:45.147690042Z",
        "event": {"level": "info", "message": "启动完成"},
        "truncated": False,
    }

    def log_handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        return CliStreamResult(
            operator.LOG_EVENT_SCHEMA,
            iter((document,)),
            display_timezone="Asia/Shanghai",
            color_mode=CliStreamColorMode.AUTO,
        )

    replacement = tuple(
        dataclasses.replace(spec, handler=log_handler) if spec.name == "logs" else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(
        cli_dependency_local_io,
        "SubprocessCommandRunner",
        lambda **_kwargs: object(),
    )
    monkeypatch.setattr(
        cli_dependency_local_io,
        "validate_control_python_runtime",
        lambda _root: None,
    )

    assert deployment_cli.main(("--operator", "logs", "backend")) == 0
    assert capsys.readouterr().out == ("2026-08-03 14:25:45.147+08:00 【信息】 服务=后端（backend） 启动完成\n")


@pytest.mark.parametrize(
    ("color", "tty_result", "expect_ansi"),
    (
        ("auto", True, True),
        ("auto", False, False),
        ("auto", OSError, False),
        ("auto", ValueError, False),
        ("always", False, True),
        ("never", True, False),
    ),
)
def test_human_log_color_strategy_respects_tty_and_explicit_mode(
    color: str,
    tty_result: bool | type[OSError] | type[ValueError],
    expect_ansi: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """human 日志仅按 auto/always/never 策略给固定严重性标签加色。"""

    class RecordingOutput:
        """记录人工写入，并模拟 TTY 查询结果或故障。"""

        def __init__(self, tty: bool | type[OSError] | type[ValueError]) -> None:
            self.writes: list[str] = []
            self.flush_count = 0
            self._tty = tty

        def write(self, value: str) -> int:
            self.writes.append(value)
            return len(value)

        def flush(self) -> None:
            self.flush_count += 1

        def isatty(self) -> bool:
            if isinstance(self._tty, bool):
                return self._tty
            raise self._tty("TTY query unavailable")

    document = {
        "schema": operator.LOG_EVENT_SCHEMA,
        "release_id": "release-color",
        "service": "gateway",
        "docker_timestamp": "2026-08-03T06:25:45.147690042Z",
        "event": {"level": "warning", "message": "连接重试"},
        "truncated": False,
    }

    def log_handler(_args: argparse.Namespace, _context: CliExecutionContext) -> CliStreamResult:
        return CliStreamResult(
            operator.LOG_EVENT_SCHEMA,
            iter((document,)),
            display_timezone="Asia/Shanghai",
            color_mode=CliStreamColorMode(color),
        )

    replacement = tuple(
        dataclasses.replace(spec, handler=log_handler) if spec.name == "logs" else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    output = RecordingOutput(tty_result)
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "SubprocessCommandRunner", lambda **_kwargs: object())
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(sys, "stdout", output)

    assert deployment_cli.main(("--operator", "logs", "gateway", "--color", color)) == 0
    rendered = "".join(output.writes)

    assert ("\x1b[" in rendered) is expect_ansi
    assert "服务=网关（gateway） 连接重试" in rendered
    assert output.flush_count == 1


def test_machine_entry_does_not_write_project_bytecode(tmp_path: Path) -> None:
    """机器入口在仓库根已位于 PYTHONPATH 时仍应确定导入且不向 release 写入字节码。"""

    cache_root = tmp_path / "python-cache"
    environment = os.environ.copy()
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    environment["PYTHONPYCACHEPREFIX"] = str(cache_root)
    environment["PYTHONPATH"] = str(ROOT)
    # 正式控制面子进程固定使用 UTF-8；测试也显式声明，避免宿主 Windows 代码页污染捕获边界。
    environment["PYTHONUTF8"] = "1"

    completed = subprocess.run(
        [sys.executable, "-S", str(ROOT / "deploy" / "deploy.py"), "--help"],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    # 证据目录自身可包含项目名称；只核对缓存中映射的源码路径。
    assert not [path for path in cache_root.rglob("*.pyc") if ROOT.name in path.relative_to(cache_root).parts]


@pytest.mark.parametrize("prune_fails", (False, True))
def test_backup_prune_uses_confirmed_catalog_operation(
    prune_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预览和精确确认后只调用持锁 prune，保留零删除回执或后端失败。"""

    digest = "a" * 64
    parsed = _parse_operator("backup", "prune")
    context = object()
    runner = StaticCommandRunner({})
    calls: list[tuple[str, str | None]] = []
    receipt = {
        "schema": "lyraflockPostgresBackupPrune/v1",
        "catalog_digest": digest,
        "deleted_count": 0,
        "deleted_refs": [],
    }
    failure = DeploymentControlError(
        Diagnostic("BACKUP_CATALOG_OPERATION_FAILED", "backup catalog", "备份验证失败", "保留备份制品")
    )

    def run_backup(
        received_context: object,
        *,
        runner: object,
        command: str,
        backup_set_ref: str | None = None,
        catalog_digest: str | None = None,
    ) -> dict[str, object]:
        assert received_context is context
        assert runner is not None
        assert backup_set_ref is None
        calls.append((command, catalog_digest))
        if command == "prune-preview":
            return {
                "catalog_digest": digest,
                "anomaly_count": 0,
                "retain_refs": ["backup-latest", "backup-previous"],
                "delete_refs": [],
            }
        assert command == "prune"
        if prune_fails:
            raise failure
        return receipt

    monkeypatch.setattr(cli_handlers, "_operator_context", lambda _args: context)
    monkeypatch.setattr(cli_dependency_operator_control, "run_backup_catalog_command", run_backup)
    monkeypatch.setenv(DEPLOYMENT_CONFIRMATION_ENVIRONMENT, f"PRUNE_BACKUPS_{digest}")

    if prune_fails:
        with pytest.raises(DeploymentControlError) as captured:
            cli_handlers._handle_backup_prune(parsed, _execution(runner))
        assert captured.value is failure
    else:
        result = cli_handlers._handle_backup_prune(parsed, _execution(runner))

        assert result.contract_id == "lyraflockPostgresBackupPrune/v1"
        assert result.document == receipt
    assert calls == [
        ("prune-preview", None),
        ("prune", digest),
    ]


@pytest.mark.parametrize(
    "retain_refs,anomaly_count,expected_code",
    [
        (["backup-latest"], 1, "BACKUP_CATALOG_INCOMPLETE"),
        ([], 0, "BACKUP_CATALOG_RESULT_INVALID"),
    ],
)
def test_backup_prune_rejects_unusable_catalog_before_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    retain_refs: list[str],
    anomaly_count: int,
    expected_code: str,
) -> None:
    """目录存在异常或没有保留组时，确认与持锁清理均不启动。"""

    parsed = _parse_operator("backup", "prune")
    context = object()
    runner = StaticCommandRunner({})
    calls: list[str] = []

    def run_backup(
        received_context: object,
        *,
        runner: object,
        command: str,
        **_kwargs: object,
    ) -> dict[str, object]:
        assert received_context is context
        assert runner is not None
        calls.append(command)
        return {
            "catalog_digest": "a" * 64,
            "anomaly_count": anomaly_count,
            "retain_refs": retain_refs,
        }

    monkeypatch.setattr(cli_handlers, "_operator_context", lambda _args: context)
    monkeypatch.setattr(cli_dependency_operator_control, "run_backup_catalog_command", run_backup)

    with pytest.raises(DeploymentControlError) as captured:
        cli_handlers._handle_backup_prune(parsed, _execution(runner))

    assert captured.value.diagnostics[0].code == expected_code
    assert calls == ["prune-preview"]


@pytest.mark.parametrize(
    "case", ("unknown-option", "unknown-command", "invalid-choice", "invalid-integer", "explicit-flag")
)
def test_operator_argument_errors_never_echo_untrusted_values(case: str, capsys: pytest.CaptureFixture[str]) -> None:
    """非法参数中的合成凭据与控制字符不得进入用法或错误正文。"""

    secret = "synthetic-credential-invalid-\x1b[31m"
    arguments = {
        "unknown-option": ("status", "--" + secret),
        "unknown-command": (secret,),
        "invalid-choice": ("logs", secret),
        "invalid-integer": ("history", "--limit", secret),
        "explicit-flag": ("logs", "all", "--follow=" + secret),
    }[case]
    with pytest.raises(SystemExit) as caught:
        cli_commands.build_operator_parser().parse_args(arguments)
    output = capsys.readouterr().err
    assert caught.value.code == 2
    assert "synthetic-credential" not in output
    assert "\x1b" not in output


def test_help_and_parameter_errors_do_not_load_execution_chains() -> None:
    """帮助、参数拒绝和公开包导入均不提前加载重型执行模块。"""

    code = """
import sys
from deploy import deploy as cli
for arguments in (("--operator", "--help"), ("--help",), ("--operator", "status", "--unknown")):
    try:
        cli.main(arguments)
    except SystemExit:
        pass
heavy = {"deploy.control_plane.build", "deploy.control_plane.candidate",
         "deploy.control_plane.promotion", "deploy.operator_control"}
assert not heavy.intersection(sys.modules)
assert not any(name.startswith("knowledge_base.") for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT)))},
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
