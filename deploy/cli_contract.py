"""Operator CLI 的参数、执行、交互、输出与帮助合同。

本模块只描述公开命令面及其静态不变量，不执行部署 handler，也不负责终端渲染。
``deploy.cli_commands`` 持有唯一命令 catalog，并用这里的类型投影 machine 与 Operator 解析器。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from deploy.control_plane.contracts import CommandRunner

RELEASE_SUMMARY_SCHEMA: Final[str] = "lyraflockDeploymentReleaseSummary/v4"
OPERATOR_HELP_CATEGORIES: Final[tuple[str, ...]] = (
    "常用",
    "部署与恢复",
    "证据与支持",
    "存储",
    "安全材料",
)


class DeploymentCommandEffect(StrEnum):
    """公开命令对受管状态的副作用类别。"""

    READ_ONLY = "read_only"
    SUPPORT_WRITE = "support_write"
    PROFILE_WRITE = "profile_write"
    PREPARATION = "preparation"
    CANDIDATE = "candidate"
    PRODUCTION = "production"

    @property
    def human_label(self) -> str:
        """返回当前副作用类别对应的中文标签。"""

        return {
            type(self).READ_ONLY: "只读",
            type(self).SUPPORT_WRITE: "写入支持材料",
            type(self).PROFILE_WRITE: "写入 Profile",
            type(self).PREPARATION: "准备安装材料",
            type(self).CANDIDATE: "候选资源变更",
            type(self).PRODUCTION: "生产状态变更",
        }[self]


class CliPrivilege(StrEnum):
    """命令进入 handler 前需要满足的宿主权限。"""

    NONE = "none"
    LINUX_ROOT = "linux_root"
    DEPLOYED_LINUX_ROOT = "deployed_linux_root"

    @property
    def human_label(self) -> str:
        """返回与实例目标一致的中文权限说明。"""

        if self is CliPrivilege.DEPLOYED_LINUX_ROOT:
            return "部署实例需 Linux root；本机实例按属主权限"
        return "Linux root" if self is CliPrivilege.LINUX_ROOT else "普通权限"


class CliTimeoutClass(StrEnum):
    """外部命令执行预算类别。"""

    QUERY = "query"
    EXTENDED = "extended"


@dataclass(frozen=True)
class ExecutionPolicy:
    """命令的权限和外部执行预算合同。"""

    privilege: CliPrivilege
    timeout_class: CliTimeoutClass


class ArgumentProjection(StrEnum):
    """参数在 Operator 路由上的投影方式。"""

    VISIBLE = "visible"
    FIXED = "fixed"


_UNSET: Final[object] = object()
type CliArgumentType = type[str] | type[int] | type[Path]


@dataclass(frozen=True)
class CliArgumentSpec:
    """当前 CLI 实际使用的 argparse 参数子集。"""

    names: tuple[str, ...]
    dest: str
    value_type: CliArgumentType = str
    choices: tuple[str, ...] = ()
    action: str | None = None
    required: bool = False
    default: object = _UNSET
    help: str = ""
    operator_projection: ArgumentProjection = ArgumentProjection.VISIBLE
    operator_fixed_value: object = _UNSET

    @property
    def positional(self) -> bool:
        """按首个登记名称是否缺少连字符前缀判断位置参数。"""

        return bool(self.names) and not self.names[0].startswith("-")

    @property
    def has_default(self) -> bool:
        """区分未设置哨兵与显式默认值；``None`` 和 ``False`` 也算已设置。"""

        return self.default is not _UNSET

    @property
    def help_default_text(self) -> str | None:
        """把显式默认值写成人工帮助文本；路径使用职责说明，未登记时返回空值。"""

        if not self.has_default:
            return None
        if isinstance(self.default, Path):
            return "入口冻结的当前仓库根"
        if isinstance(self.default, bool):
            return "true" if self.default else "false"
        if self.default is None:
            return "无"
        return str(self.default)

    def validate(self) -> None:
        """验证登记项只使用受支持的 argparse 子集。"""

        optional_names_valid = all(re.fullmatch(r"--[a-z][a-z0-9-]*", name) for name in self.names)
        positional_names_valid = len(self.names) == 1 and self.names[0] == self.dest
        if (
            not self.names
            or re.fullmatch(r"[a-z][a-z0-9_]*", self.dest) is None
            or self.value_type not in {str, int, Path}
            or self.action not in {None, "store_true"}
            or (self.positional and not positional_names_valid)
            or (not self.positional and not optional_names_valid)
            or (self.action == "store_true" and self.value_type is not str)
            or (self.choices and self.action is not None)
            or (self.operator_projection is ArgumentProjection.FIXED and self.operator_fixed_value is _UNSET)
            or (
                self.operator_projection is ArgumentProjection.FIXED
                and self.choices
                and self.operator_fixed_value not in self.choices
            )
            or (self.operator_projection is not ArgumentProjection.FIXED and self.operator_fixed_value is not _UNSET)
        ):
            raise RuntimeError(f"CLI 参数合同非法：{self.dest}")

    def add_to_parser(
        self,
        parser: argparse.ArgumentParser,
        *,
        operator: bool,
    ) -> None:
        """按入口登记参数；人工入口的固定参数只设置默认值，其余交给 argparse。

        参数定义先通过校验，帮助中的默认值说明仅用于人工入口。"""

        self.validate()
        projection = self.operator_projection if operator else ArgumentProjection.VISIBLE
        if projection is ArgumentProjection.FIXED:
            parser.set_defaults(**{self.dest: self.operator_fixed_value})
            return
        keyword: dict[str, Any] = {}
        if not self.positional:
            keyword["dest"] = self.dest
            keyword["required"] = self.required
        if self.action is not None:
            keyword["action"] = self.action
        else:
            keyword["type"] = self.value_type
            if self.choices:
                keyword["choices"] = self.choices
        if self.default is not _UNSET:
            keyword["default"] = self.default
        if self.help:
            keyword["help"] = (
                f"{self.help}；默认 {self.help_default_text}"
                if operator and self.help_default_text is not None
                else self.help
            )
        parser.add_argument(*self.names, **keyword)


class CliExitPolicy(StrEnum):
    """文档成功输出后的退出码计算政策。"""

    SUCCESS = "success"
    DOCUMENT_EXIT_CODE = "document_exit_code"
    PARTIAL_COLLECTION = "partial_collection"


class CliOutputKind(StrEnum):
    """命令返回单一文档或事件流。"""

    DOCUMENT = "document"
    STREAM = "stream"


class CliStreamColorMode(StrEnum):
    """Human 事件流允许使用的终端颜色策略。"""

    AUTO = "auto"
    ALWAYS = "always"
    NEVER = "never"


CLI_STREAM_COLOR_MODES: Final[tuple[str, ...]] = tuple(mode.value for mode in CliStreamColorMode)


@dataclass(frozen=True)
class OutputContract:
    """命令允许返回的合同闭集与退出政策。"""

    kind: CliOutputKind
    contract_ids: tuple[str, ...]
    exit_policy: CliExitPolicy = CliExitPolicy.SUCCESS

    def exit_code(self, document: Mapping[str, object]) -> int:
        """按政策返回退出码：普通成功为 0，分级文档采用其 0/1/2，部分采集为 1。

        分级文档的退出码字段非法时返回 3；文档身份由调用方先行校验。"""

        if self.exit_policy is CliExitPolicy.SUCCESS:
            return 0
        if self.exit_policy is CliExitPolicy.DOCUMENT_EXIT_CODE:
            value = document.get("exit_code")
            return value if type(value) is int and value in {0, 1, 2} else 3
        completeness = document.get("completeness")
        collection_status = (
            completeness.get("collection_status")
            if isinstance(completeness, Mapping)
            else document.get("collection_status")
        )
        return 1 if collection_status == "partial" else 0


@dataclass(frozen=True)
class InteractionContract:
    """命令对终端与预览合同的显式需求。"""

    tty_required: bool = False
    may_prompt: bool = False
    preview_contract_ids: tuple[str, ...] = ()


class HelpExampleKind(StrEnum):
    """帮助示例是否已经具备可直接解析的现场参数。"""

    DIRECT = "direct"
    TEMPLATE = "template"


@dataclass(frozen=True)
class HelpExample:
    """从命令登记派生前缀、只保存参数和值来源的帮助示例。"""

    kind: HelpExampleKind
    arguments: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True)
class HelpContract:
    """Operator 帮助与命令参考共享的说明、分类和调用示例。"""

    summary: str
    description: str
    category: str
    examples: tuple[HelpExample, ...]


@dataclass(frozen=True)
class CliDocumentResult:
    """单文档结果、人工定位事实及显式结构化标准输出选择。"""

    contract_id: str
    document: Mapping[str, object]
    human_context: Mapping[str, object] | None = None
    structured_stdout: bool = False


@dataclass(frozen=True)
class CliStreamResult:
    """handler 显式声明事件身份及 Human 展示参数的流结果。"""

    event_contract_id: str
    events: Iterable[Mapping[str, object]]
    display_timezone: str | None = None
    color_mode: CliStreamColorMode = CliStreamColorMode.NEVER
    empty_message: str | None = None
    summarize_authorization: bool = False


type CliResult = CliDocumentResult | CliStreamResult


class CliInteraction(Protocol):
    """handler 唯一允许使用的终端交互端口。"""

    @property
    def operator_mode(self) -> bool:
        """返回当前是否由 Human Operator 入口调用。"""

    @property
    def stdin_tty(self) -> bool:
        """返回 stdin 是否为 TTY。"""

    @property
    def stderr_tty(self) -> bool:
        """返回 stderr 是否为 TTY。"""

    @property
    def stdout_tty(self) -> bool:
        """返回 stdout 是否为 TTY。"""

    def show_preview(self, result: CliDocumentResult) -> None:
        """在确认或修改前向 stderr 展示已验证的公开预览，展示失败必须阻止后续动作。"""

    def confirmation(self, expected: str, provided: str | None) -> str | None:
        """取得显式或终端确认输入；期望词写 stderr，交互输入读 stdin。

        无输入可用时返回空值，调用方负责比较期望词与实际输入。"""


@dataclass(frozen=True)
class CliExecutionContext:
    """handler 的交互依赖；首次请求外部执行器时冻结其策略环境。"""

    runner_factory: Callable[[], CommandRunner]
    interaction: CliInteraction

    @cached_property
    def runner(self) -> CommandRunner:
        """同一命令的全部阶段共用一个已核验执行器。"""

        return self.runner_factory()


type CommandHandler = Callable[[argparse.Namespace, CliExecutionContext], CliResult]


@dataclass(frozen=True)
class CommandDescription:
    """canonical 命令与可选 Operator 路由的唯一登记项。"""

    name: str
    effect: DeploymentCommandEffect
    arguments: tuple[CliArgumentSpec, ...]
    handler_key: str
    execution: ExecutionPolicy
    interaction: InteractionContract
    output: OutputContract
    help: HelpContract
    confirmation_prefix: str | None = None
    operator_path: tuple[str, ...] = ()
    instance_argument: Literal["--instance-root", "--desired"] | None = None

    def project_arguments(
        self,
        parser: argparse.ArgumentParser,
        *,
        operator: bool,
    ) -> None:
        """投影当前入口的可见和固定参数，并把命令身份及入口模式绑定到解析结果。"""

        for argument in self.arguments:
            argument.add_to_parser(parser, operator=operator)
        parser.set_defaults(command_spec=self, operator_mode=operator)


@dataclass(frozen=True, kw_only=True)
class DeploymentCommandSpec(CommandDescription):
    """在解析入口附加已核对的处理器，静态命令表不导入执行模块。"""

    handler: CommandHandler


def command_invocation_prefix(
    spec: CommandDescription,
    *,
    operator: bool,
    command_name: str = "lyfk",
) -> tuple[str, ...]:
    """从登记项形成不含参数的机器或人工调用前缀。

    人工入口使用实例命令名和嵌套路由，未登记该路由时抛出 RuntimeError；
    机器入口使用解释器、release 脚本及 canonical 命令名的 shell 模板。"""

    if operator:
        if not spec.operator_path:
            raise RuntimeError(f"命令未登记 Operator 路由：{spec.name}")
        return (command_name, *spec.operator_path)
    return ('"$DEPLOY_PYTHON"', '"$RELEASE_ROOT/deploy/deploy.py"', spec.name)


def render_help_example(
    spec: CommandDescription, example: HelpExample, *, command_name: str = "lyfk"
) -> str:
    """将登记路由前缀与示例参数组成单行调用文本；有人工路由时使用实例命令名。"""

    prefix = command_invocation_prefix(spec, operator=bool(spec.operator_path), command_name=command_name)
    return " ".join((*prefix, *example.arguments))


_OPERATOR_COMMAND_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])lyfk"
    r"(?=[ \t]+(?:--)?[a-z][a-z0-9-]*(?![\w/\\-]|\.[\w./\\-]))"
)


def operator_text_with_command_name(text: str, command_name: str) -> str:
    """按同一行命令词边界替换入口名，保留路径、文件名和已有实例名称。"""

    return _OPERATOR_COMMAND_REFERENCE.sub(command_name, text)


_EXAMPLE_TEMPLATE_TOKEN: Final[re.Pattern[str]] = re.compile(r"<[A-Z][A-Z0-9_]*>")
_BARE_EXAMPLE_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_-]*(?:\.[A-Za-z0-9._-]+)?")
_SAFE_EXAMPLE_TOKEN: Final[re.Pattern[str]] = re.compile(
    r"(?:--[a-z][a-z0-9-]*|<[A-Z][A-Z0-9_]*>|[A-Za-z0-9][A-Za-z0-9_./:=+@,-]*)"
)


def _projected_example_arguments(
    spec: CommandDescription,
    *,
    operator: bool,
) -> tuple[CliArgumentSpec, ...]:
    """返回当前入口实际接收的参数；人工入口已固定的参数不出现在输入示例中。"""

    return tuple(
        argument
        for argument in spec.arguments
        if (argument.operator_projection if operator else ArgumentProjection.VISIBLE) is ArgumentProjection.VISIBLE
    )


def _representative_template_value(argument: CliArgumentSpec, token: str) -> str:
    """为模板占位符选择满足类型和 choices 的代表值，以校验语法；普通值原样保留。"""

    if _EXAMPLE_TEMPLATE_TOKEN.fullmatch(token) is None:
        return token
    if argument.choices:
        return argument.choices[0]
    return "1" if argument.value_type is int else "example"


def _help_examples_valid(spec: CommandDescription) -> bool:
    """校验示例分类、参数投影和 argparse 语法保持一致。"""

    operator = bool(spec.operator_path)
    projected = _projected_example_arguments(spec, operator=operator)
    options = {name: argument for argument in projected if not argument.positional for name in argument.names}
    positionals = tuple(argument for argument in projected if argument.positional)
    for example in spec.help.examples:
        kind: object = example.kind
        if not isinstance(kind, HelpExampleKind):
            return False
        if any(
            not token
            or token != token.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in token)
            or _BARE_EXAMPLE_PLACEHOLDER.fullmatch(token) is not None
            or (("<" in token or ">" in token) and _EXAMPLE_TEMPLATE_TOKEN.fullmatch(token) is None)
            or _SAFE_EXAMPLE_TOKEN.fullmatch(token) is None
            for token in example.arguments
        ):
            return False
        has_template = any(_EXAMPLE_TEMPLATE_TOKEN.fullmatch(token) is not None for token in example.arguments)
        if (kind is HelpExampleKind.DIRECT and has_template) or (
            kind is HelpExampleKind.TEMPLATE and (not has_template or not example.note)
        ):
            return False
        positional_index = 0
        index = 0
        normalized: list[str] = []
        while index < len(example.arguments):
            token = example.arguments[index]
            argument = options.get(token)
            if argument is not None:
                normalized.append(token)
                index += 1
                if argument.action == "store_true" or index >= len(example.arguments):
                    continue
                value = example.arguments[index]
            elif token.startswith("--"):
                normalized.append(token)
                index += 1
                continue
            else:
                argument = positionals[positional_index] if positional_index < len(positionals) else None
                positional_index += 1
                value = token
            if argument is not None:
                stable_literal = bool(argument.choices and value in argument.choices) or (
                    argument.has_default and not isinstance(argument.default, Path) and value == str(argument.default)
                )
                is_template = _EXAMPLE_TEMPLATE_TOKEN.fullmatch(value) is not None
                if kind is HelpExampleKind.DIRECT and not stable_literal:
                    return False
                if kind is HelpExampleKind.TEMPLATE and not stable_literal and not is_template:
                    return False
            normalized.append(_representative_template_value(argument, value) if argument is not None else value)
            index += 1
        if example.note is not None and (
            not example.note.strip()
            or example.note != example.note.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in example.note)
        ):
            return False
        parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
        spec.project_arguments(parser, operator=operator)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(normalized)
        except (argparse.ArgumentError, SystemExit, TypeError, ValueError):
            return False
    return True


def validate_document_result(
    result: CliDocumentResult,
    output: OutputContract,
) -> Mapping[str, object]:
    """核对文档输出类别、处理器声明身份和允许合同，返回 Schema 匹配的原文档。

    任一身份不匹配时抛出 RuntimeError；本边界不替代生产者的字段级校验。"""

    if (
        output.kind is not CliOutputKind.DOCUMENT
        or result.contract_id not in output.contract_ids
        or result.document.get("schema") != result.contract_id
    ):
        raise RuntimeError("CLI 文档结果未满足登记输出合同")
    return result.document


def validate_stream_result(
    result: CliStreamResult,
    output: OutputContract,
) -> None:
    """核对流输出类别与处理器声明的事件合同身份，不匹配时抛出 RuntimeError。"""

    if output.kind is not CliOutputKind.STREAM or result.event_contract_id not in output.contract_ids:
        raise RuntimeError("CLI 事件流未满足登记输出合同")


def validate_stream_event(
    event: Mapping[str, object],
    *,
    contract_id: str,
) -> None:
    """在写入 stdout 前核对事件 Schema 与登记流身份，不匹配时抛出 RuntimeError。"""

    if event.get("schema") != contract_id:
        raise RuntimeError("CLI 流事件 Schema 与登记合同不一致")


def validate_command_specs[T: CommandDescription](
    command_specs: Sequence[T],
) -> tuple[T, ...]:
    """校验名称、路由、参数、帮助示例及交互输出合同，按登记顺序返回命令元组。

    空目录、重名、路由前缀冲突或静态合同不成立时抛出 RuntimeError。"""

    specs = tuple(command_specs)
    names = tuple(spec.name for spec in specs)
    routes = tuple(spec.operator_path for spec in specs if spec.operator_path)
    route_prefix_conflict = any(
        left != right and len(left) < len(right) and right[: len(left)] == left for left in routes for right in routes
    )
    for spec in specs:
        for argument in spec.arguments:
            argument.validate()
        destinations = tuple(argument.dest for argument in spec.arguments)
        if (
            re.fullmatch(r"[a-z][a-z0-9-]{0,63}", spec.name) is None
            or not spec.handler_key
            or (isinstance(spec, DeploymentCommandSpec) and not callable(spec.handler))
            or not spec.output.contract_ids
            or len(spec.output.contract_ids) != len(set(spec.output.contract_ids))
            or any(not isinstance(contract_id, str) or not contract_id for contract_id in spec.output.contract_ids)
            or (spec.output.kind is CliOutputKind.STREAM and spec.output.exit_policy is not CliExitPolicy.SUCCESS)
            or len(destinations) != len(set(destinations))
            or any(not argument.help for argument in spec.arguments)
            or not spec.help.summary
            or not spec.help.description
            or not spec.help.category
            or not spec.help.examples
            or not _help_examples_valid(spec)
            or (spec.operator_path and spec.help.category not in OPERATOR_HELP_CATEGORIES)
            or any(re.fullmatch(r"[a-z][a-z0-9-]{0,63}", segment) is None for segment in spec.operator_path)
            or len(spec.interaction.preview_contract_ids) != len(set(spec.interaction.preview_contract_ids))
            or any(
                not isinstance(contract_id, str) or not contract_id
                for contract_id in spec.interaction.preview_contract_ids
            )
            or spec.interaction.may_prompt != (spec.confirmation_prefix is not None)
            or (
                spec.confirmation_prefix is not None
                and re.fullmatch(r"[A-Z][A-Z0-9_]*_", spec.confirmation_prefix) is None
            )
            or (spec.effect is DeploymentCommandEffect.READ_ONLY and spec.confirmation_prefix is not None)
        ):
            raise RuntimeError(f"DeploymentCommandSpec 合同非法：{spec.name}")
    if not specs or len(names) != len(set(names)) or len(routes) != len(set(routes)) or route_prefix_conflict:
        raise RuntimeError("DeploymentCommandSpec 未形成唯一闭集")
    return specs


__all__ = [
    "ArgumentProjection",
    "CLI_STREAM_COLOR_MODES",
    "CliArgumentSpec",
    "CliDocumentResult",
    "CliExecutionContext",
    "CliExitPolicy",
    "CliInteraction",
    "CliOutputKind",
    "CliPrivilege",
    "CliResult",
    "CliStreamColorMode",
    "CliStreamResult",
    "CliTimeoutClass",
    "CommandDescription",
    "CommandHandler",
    "DeploymentCommandEffect",
    "DeploymentCommandSpec",
    "ExecutionPolicy",
    "HelpExample",
    "HelpExampleKind",
    "HelpContract",
    "InteractionContract",
    "OutputContract",
    "OPERATOR_HELP_CATEGORIES",
    "command_invocation_prefix",
    "render_help_example",
    "RELEASE_SUMMARY_SCHEMA",
    "validate_command_specs",
    "validate_document_result",
    "validate_stream_event",
    "validate_stream_result",
]
