"""绑定部署命令处理器，构造人工和机器入口的参数解析器。"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, NoReturn

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_DEFAULT_COMMAND_NAME,
    parse_deployment_command_name,
)
from agent_contracts.deployment.container import OPERATOR_ENTRY_ARGUMENT
from deploy import cli_handlers
from deploy.cli_catalog import COMMAND_DESCRIPTIONS
from deploy.cli_contract import (
    OPERATOR_HELP_CATEGORIES,
    CommandHandler,
    DeploymentCommandSpec,
    HelpExampleKind,
    operator_text_with_command_name,
    render_help_example,
    validate_command_specs,
)
from scripts.common.repository_layout import REPOSITORY_ROOT


def bind_commands(handlers: Mapping[str, CommandHandler]) -> tuple[DeploymentCommandSpec, ...]:
    """处理器与声明严格对应，不允许遗漏或挂入未声明的执行路径。"""
    if set(handlers) != {item.handler_key for item in COMMAND_DESCRIPTIONS}:
        raise RuntimeError("部署命令处理器与声明不一致")
    return validate_command_specs(tuple(
        DeploymentCommandSpec(**vars(item), handler=handlers[item.handler_key]) for item in COMMAND_DESCRIPTIONS
    ))


COMMAND_SPECS: Final = bind_commands(cli_handlers.HANDLERS)


class _MachineArgumentParser(argparse.ArgumentParser):
    """按当前登记合同为机器命令提供中文帮助和脱敏参数诊断。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _OperatorHelpFormatter)
        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)
        self._positionals.title = "命令或位置参数"
        self._optionals.title = "选项"
        self.add_argument("-h", "--help", action="help", help="显示帮助并退出")

    def error(self, message: str) -> NoReturn:
        """参数值可能包含私有路径，拒绝时不回显原始输入。"""

        del message
        self.print_usage(sys.stderr)
        self.exit(2, f"参数不符合当前命令要求；请运行 {self.prog} --help 核对参数。\n")


def build_parser() -> argparse.ArgumentParser:
    """从命令登记生成 canonical 解析器，参数、处理器与副作用元数据来自同一登记项。"""

    parser = _MachineArgumentParser(
        description="lyraflock 首次安装与实例管理",
        allow_abbrev=False,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for spec in COMMAND_SPECS:
        command_parser = subparsers.add_parser(
            spec.name,
            help=spec.help.summary,
            description=spec.help.description,
            allow_abbrev=False,
        )
        spec.project_arguments(command_parser, operator=False)
    return parser


def _operator_help_epilog(
    operator_specs: Sequence[DeploymentCommandSpec],
) -> str:
    """按登记分类生成 Operator 根帮助，不维护第二份路由表。"""

    lines: list[str] = []
    for category in OPERATOR_HELP_CATEGORIES:
        category_specs = tuple(spec for spec in operator_specs if spec.help.category == category)
        if not category_specs:
            continue
        lines.append(f"{category}：")
        for spec in category_specs:
            lines.append(
                f"  {' '.join(spec.operator_path):28} {spec.help.summary}"
                f" [{spec.execution.privilege.human_label}；{spec.effect.human_label}]"
            )
    return "\n".join(lines)


def _operator_group_summary(
    prefix: tuple[str, ...],
    operator_specs: Sequence[DeploymentCommandSpec],
) -> str:
    """从当前 catalog 派生一个非叶路由组的子命令摘要。"""

    summaries = tuple(
        spec.help.summary
        for spec in operator_specs
        if len(spec.operator_path) > len(prefix) and spec.operator_path[: len(prefix)] == prefix
    )
    if not summaries:
        raise RuntimeError("Operator 路由组没有登记叶命令")
    return "；".join(dict.fromkeys(summaries))


class _OperatorHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """保留分组排版并把 argparse 固定 usage 标签本地化。"""

    def _format_usage(self, *args: Any, **kwargs: Any) -> str:
        return super()._format_usage(*args, **kwargs).replace("usage:", "用法:", 1)


class _OperatorArgumentParser(argparse.ArgumentParser):
    """为所有 Operator 路由统一提供中文帮助骨架。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _OperatorHelpFormatter)
        kwargs.setdefault("allow_abbrev", False)
        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)
        self._operator_leaf_parsers: dict[str, _OperatorArgumentParser] = {}
        self._positionals.title = "位置参数"
        self._optionals.title = "选项"
        self.add_argument("-h", "--help", action="help", help="显示帮助并退出")

    def parse_args(
        self,
        args: Iterable[str] | None = None,
        namespace: Any = None,
    ) -> Any:
        """把根解析器发现的剩余参数归回已经选中的叶命令。"""

        parsed, remaining = self.parse_known_args(args, namespace)
        if remaining:
            command_spec = getattr(parsed, "command_spec", None)
            target = (
                self._operator_leaf_parsers.get(command_spec.name, self)
                if isinstance(command_spec, DeploymentCommandSpec)
                else self
            )
            target.error("unrecognized arguments: ")
        return parsed

    def error(self, message: str) -> NoReturn:
        """把 argparse 的实现文本收口为当前命令可处置的中文诊断。"""

        required_prefix = "the following arguments are required: "
        invalid_choice = re.fullmatch(
            r"argument ([^:]+): invalid choice: (.+) \(choose from (.+)\)", message, re.DOTALL
        )
        invalid_integer = re.fullmatch(r"argument ([^:]+): invalid int value: .+", message)
        missing_value = re.fullmatch(r"argument ([^:]+): expected one argument", message)
        unexpected_flag_value = re.fullmatch(r"argument ([^:]+): ignored explicit argument .+", message)
        if message.startswith(required_prefix):
            missing = message.removeprefix(required_prefix)
            reason = "缺少子命令" if "_operator_command" in missing else f"缺少必填参数：{missing}"
        elif invalid_choice is not None:
            argument = invalid_choice.group(1)
            action = next(
                (item for item in self._actions if argument in (item.dest, "/".join(item.option_strings))), None
            )
            choices = ", ".join(str(value) for value in action.choices) if action and action.choices else "查看帮助"
            reason = (
                f"未知子命令；可用子命令：{choices}"
                if argument.startswith("_operator_command")
                else f"参数 {action.dest if not action.option_strings else '/'.join(action.option_strings)} "
                f"的值不受支持；可选值：{choices}"
                if action is not None
                else "参数不符合当前命令合同"
            )
        elif invalid_integer is not None:
            reason = f"参数 {invalid_integer.group(1)} 必须为整数"
        elif missing_value is not None:
            reason = f"参数 {missing_value.group(1)} 缺少值"
        elif unexpected_flag_value is not None:
            argument = unexpected_flag_value.group(1)
            reason = f"参数 {argument} 不接受值；直接使用 {argument}"
        elif message.startswith("unrecognized arguments: "):
            reason = "无法识别参数；允许的参数请查看当前命令帮助"
        else:
            reason = "参数不符合当前命令合同"
        self.print_usage(sys.stderr)
        self.exit(2, f"参数错误：{reason}\n查看当前命令帮助：{self.prog} --help\n")


def _operator_example_epilog(spec: DeploymentCommandSpec, command_name: str) -> str:
    """按结构化分类渲染不冒充现场值的调用示例。"""

    lines = ["调用示例（“可直接运行”仅表示无需替换参数，仍检查权限与现场状态）："]
    for example in spec.help.examples:
        label = "可直接运行" if example.kind is HelpExampleKind.DIRECT else "替换现场值后运行"
        lines.append(f"  {label}：{render_help_example(spec, example, command_name=command_name)}")
        if example.note is not None:
            lines.append(f"    值来源：{operator_text_with_command_name(example.note, command_name)}")
    return "\n".join(lines)


def build_operator_parser(command_name: str = DEPLOYMENT_DEFAULT_COMMAND_NAME) -> argparse.ArgumentParser:
    """按 Operator 投影生成嵌套解析器，使用 Human 输出并复用 machine 参数合同与处理器。"""

    operator_specs = tuple(spec for spec in COMMAND_SPECS if spec.operator_path)
    command_name = parse_deployment_command_name(command_name)
    parser = _OperatorArgumentParser(
        prog=command_name,
        description="LyraFlock 实例管理请运行 ./lyfk instance --help。以下提供部署、诊断、模型、备份与恢复命令。",
        epilog=_operator_help_epilog(operator_specs),
    )
    parser.set_defaults(operator_command_name=command_name)
    parser.add_argument("--bound-deployment-root", type=Path, help=argparse.SUPPRESS)
    parsers_by_prefix: dict[tuple[str, ...], argparse.ArgumentParser] = {(): parser}
    subparsers_by_prefix: dict[tuple[str, ...], Any] = {}
    for command_spec in sorted(
        operator_specs,
        key=lambda item: item.operator_path or (),
    ):
        path = command_spec.operator_path
        prefix: tuple[str, ...] = ()
        for segment in path:
            parent_prefix = prefix
            prefix = (*prefix, segment)
            if prefix in parsers_by_prefix:
                continue
            parent_parser = parsers_by_prefix[parent_prefix]
            subparsers = subparsers_by_prefix.get(parent_prefix)
            if subparsers is None:
                destination = "_operator_command" + ("_" + "_".join(parent_prefix) if parent_prefix else "")
                subparsers = parent_parser.add_subparsers(dest=destination, required=True)
                subparsers_by_prefix[parent_prefix] = subparsers
            is_leaf = prefix == path
            summary = command_spec.help.summary if is_leaf else _operator_group_summary(prefix, operator_specs)
            parsers_by_prefix[prefix] = subparsers.add_parser(
                segment,
                help=summary,
                description=command_spec.help.description if is_leaf else f"包含：{summary}",
            )
        route_parser = parsers_by_prefix[path]
        route_parser.description = (
            f"{command_spec.help.description}\n\n"
            f"权限：{command_spec.execution.privilege.human_label}；"
            f"副作用：{command_spec.effect.human_label}"
        )
        route_parser.epilog = _operator_example_epilog(command_spec, command_name)
        route_parser.formatter_class = _OperatorHelpFormatter
        command_spec.project_arguments(route_parser, operator=True)
        for action in route_parser._actions:
            if isinstance(action.help, str):
                action.help = operator_text_with_command_name(action.help, command_name)
        if not isinstance(route_parser, _OperatorArgumentParser):
            raise RuntimeError(f"Operator 叶命令未使用统一解析器：{command_spec.name}")
        parser._operator_leaf_parsers[command_spec.name] = route_parser
    return parser


def _operator_command_name(arguments: Sequence[str]) -> str:
    """从冻结实例身份读取安装命令名；帮助不依赖 Profile 或派生材料。"""

    if len(arguments) < 3 or arguments[1] != "--bound-deployment-root":
        return DEPLOYMENT_DEFAULT_COMMAND_NAME
    from deploy.control_plane.diagnostics import control_error
    from deploy.control_plane.instance import read_release_instance_identity

    binding = read_release_instance_identity(REPOSITORY_ROOT)[0]
    if Path(arguments[2]) != Path(str(binding["deployment_root"])):
        raise control_error("INSTANCE_TARGET_MISMATCH", "entry", "安装入口与冻结实例绑定不一致",
                          "使用目标实例自己的命令入口")
    return parse_deployment_command_name(str(binding["command_name"]))


def parse_cli_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """按入口标记选择人工嵌套路由或 canonical 扁平路由，并绑定对应命令合同。

    ``argv`` 为 ``None`` 时读取当前进程参数；显式本机运行根按调用目录绝对化并消除点段。
    """

    raw_arguments = tuple(sys.argv[1:] if argv is None else argv)
    if raw_arguments[:1] == (OPERATOR_ENTRY_ARGUMENT,):
        parser = build_operator_parser(_operator_command_name(raw_arguments))
        raw_arguments = raw_arguments[1:]
    else:
        parser = build_parser()
    args = parser.parse_args(raw_arguments)
    runtime_root = getattr(args, "runtime_root", None)
    if isinstance(runtime_root, Path):
        try:
            args.runtime_root = Path(os.path.abspath(runtime_root))
        except OSError:
            parser.error("运行根无法按调用目录解析")
    return args
