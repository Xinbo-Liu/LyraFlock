"""从唯一 ``COMMAND_DESCRIPTIONS`` catalog 生成或检查 Operator CLI 命令参考。

生成过程只读取静态命令合同，不构造运行上下文、不读取环境、Docker、网络或部署状态。输出通过仓库
既有原子/CAS 边界写回；生产 ``lyfk`` 不导入本模块。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from agent_contracts.deployment.release import (
    DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from deploy.cli_catalog import COMMAND_DESCRIPTIONS
from deploy.cli_contract import (
    OPERATOR_HELP_CATEGORIES,
    ArgumentProjection,
    CliArgumentSpec,
    CliOutputKind,
    CliTimeoutClass,
    CommandDescription,
    HelpExampleKind,
    command_invocation_prefix,
    render_help_example,
    validate_command_specs,
)
from deploy.control_plane.contracts import DEPLOYMENT_CONFIRMATION_ENVIRONMENT
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_documents import (
    OPERATOR_CLI_COMMAND_REFERENCE_MARKER,
    OPERATOR_CLI_COMMAND_REFERENCE_PATH,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import (
    read_repository_text_file,
    write_repository_text_file,
)


def _argument_token(argument: CliArgumentSpec, *, operator: bool) -> str | None:
    """生成已校验参数的命令语法；Operator 投影中固定的参数返回 ``None``。"""

    projection = argument.operator_projection if operator else ArgumentProjection.VISIBLE
    if projection is not ArgumentProjection.VISIBLE:
        return None
    if argument.positional:
        token = "{" + ",".join(argument.choices) + "}" if argument.choices else argument.dest.upper()
    else:
        name = argument.names[0]
        if argument.action == "store_true":
            token = name
        else:
            value = "|".join(argument.choices) if argument.choices else argument.dest.upper()
            token = f"{name} <{value}>"
    required = argument.positional or argument.required
    return token if required else f"[{token}]"


def _command_syntax(spec: CommandDescription, *, operator: bool) -> str:
    """从命令与参数登记生成 machine 或 Operator 调用语法，不含本机绝对路径。"""

    prefix = " ".join(command_invocation_prefix(spec, operator=operator))
    arguments = tuple(
        token for argument in spec.arguments if (token := _argument_token(argument, operator=operator)) is not None
    )
    return " ".join((prefix, *arguments))


def _argument_description(argument: CliArgumentSpec) -> str:
    """将参数类型、必填性、选项、默认值和 Operator 投影渲染为中文 Markdown 列表项。"""

    type_name = {str: "字符串", int: "整数", Path: "路径"}[argument.value_type]
    details = ["必填" if argument.positional or argument.required else "可选"]
    if argument.action == "store_true":
        details.append("布尔开关，缺省为 false")
    else:
        details.append(type_name)
    if argument.choices:
        details.append("可选值 " + "、".join(f"`{choice}`" for choice in argument.choices))
    default = argument.help_default_text
    if default is not None:
        details.append(f"默认 `{default}`")
    if argument.operator_projection is ArgumentProjection.FIXED:
        details.append(f"Operator 固定为 `{argument.operator_fixed_value}`")
    label = argument.names[0] if argument.positional else " / ".join(argument.names)
    return f"- `{label}`：{argument.help}；{'；'.join(details)}。"


def _execution_text(spec: CommandDescription) -> str:
    """按执行合同渲染权限和以秒计的单条外部命令预算。"""

    privilege = spec.execution.privilege.human_label
    timeout = (
        DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS
        if spec.execution.timeout_class is CliTimeoutClass.EXTENDED
        else DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS
    )
    return f"{privilege}；`{spec.execution.timeout_class.value}` 单条外部命令默认预算 {timeout} 秒"


def _interaction_text(spec: CommandDescription) -> str:
    """按交互合同渲染终端、确认提示、预览和非交互确认要求。"""

    items = ["要求 TTY" if spec.interaction.tty_required else "不强制 TTY"]
    items.append("可能提示确认" if spec.interaction.may_prompt else "无确认提示")
    if spec.interaction.preview_contract_ids:
        previews = "、".join(f"`{item}`" for item in spec.interaction.preview_contract_ids)
        items.append(f"预览合同 {previews}")
    if spec.confirmation_prefix is not None:
        items.append(f"确认前缀 `{spec.confirmation_prefix}`")
        if not spec.interaction.tty_required:
            items.append(f"非交互确认通过 `{DEPLOYMENT_CONFIRMATION_ENVIRONMENT}` 提供完整确认词")
    return "；".join(items)


def _command_lines(spec: CommandDescription) -> list[str]:
    """将一条 canonical 命令的标题、调用面、合同属性、参数和示例渲染为 Markdown 行。"""

    operator_route = "无（仅 machine）"
    if spec.operator_path:
        operator_route = f"`{_command_syntax(spec, operator=True)}`"
    output_kind = "事件流" if spec.output.kind is CliOutputKind.STREAM else "文档"
    outputs = "、".join(f"`{contract_id}`" for contract_id in spec.output.contract_ids)
    lines = [
        f"### `{spec.name}` — {spec.help.summary}",
        "",
        spec.help.description,
        "",
        f"- Canonical：`{_command_syntax(spec, operator=False)}`",
        f"- Operator：{operator_route}",
        f"- 副作用：{spec.effect.human_label}（`{spec.effect.value}`）",
        f"- 执行：{_execution_text(spec)}",
        f"- 交互：{_interaction_text(spec)}",
        f"- 输出：{output_kind}；允许合同 {outputs}；退出政策 `{spec.output.exit_policy.value}`",
    ]
    if spec.arguments:
        lines.extend(("- 参数：", ""))
        lines.extend("  " + _argument_description(argument) for argument in spec.arguments)
    lines.extend(("", "- 调用示例：", ""))
    for example in spec.help.examples:
        if spec.operator_path:
            label = "可直接运行" if example.kind is HelpExampleKind.DIRECT else "替换现场值后运行"
        else:
            label = (
                "自动化调用（无需替换命令参数）"
                if example.kind is HelpExampleKind.DIRECT
                else "自动化调用（替换现场值）"
            )
        lines.append(f"  - {label}：`{render_help_example(spec, example)}`")
        if example.note is not None:
            lines.append(f"    - 值来源：{example.note}")
    lines.append("")
    return lines


def render_operator_cli_reference() -> str:
    """从当前唯一命令 catalog 渲染完整 Markdown。

    返回:
        str: 带生成标记、全量 canonical 命令和 Operator 分类索引的 UTF-8 Markdown。

    异常:
        RuntimeError: 命令 catalog 未满足唯一性或静态合同闭包时抛出。
    """

    specs = validate_command_specs(COMMAND_DESCRIPTIONS)
    operator_specs = tuple(spec for spec in specs if spec.operator_path)
    lines = [
        OPERATOR_CLI_COMMAND_REFERENCE_MARKER,
        "# LyraFlock Operator CLI 命令参考",
        "",
        f"命令目录提供 {len(specs)} 条机器命令，其中 {len(operator_specs)} 条也可通过人工入口调用。",
        "机器入口将最终结果和流事件以规范 JSON 写入 stdout。人工入口也将最终结果写入 stdout。",
        "两种入口都将预览、提示、进度和错误诊断写入 stderr，并以退出码表示结果状态。",
        "",
        "人工示例使用默认安装名称 `lyfk`。自定义名称的实例使用安装时指定的命令。",
        "实例根下的工作台入口自动传入配置根或编辑目录。下文列出完整发布入口的参数，日常调用见[实例配置手册](../instance-configuration.md)。",
        "“可直接运行”表示示例参数完整。命令仍会核对权限和实例状态，并按需显示预览、请求确认。",
        "自动化示例中的 `RELEASE_ROOT` 和 `DEPLOY_PYTHON` 必须指向同一份已核验材料。",
        "标准包通过包根和 `management.python` 或准备回执定位随包解释器；源码部署按运维手册",
        "从 `.python-version` 定位受管解释器。两种方式均可从任意工作目录调用。",
        "",
        "已安装入口绑定自身部署根。通过源码入口查询实例时，按命令提供 `--profile` 或 `--deployment-root`。",
        "源码 `tools validate` 省略目标时仅验证软件定义。模型与插件管理、工具验证与状态查询、网络查询",
        "也可用 `--runtime-root` 指定本机应用。该选项与部署实例参数互斥。相对路径从调用时的工作目录",
        "计算，按词法折叠点段并保留符号链接，由实例和文件检查继续校验。",
        "在日常运维中，Profile 用于选择实例；执行 `deploy` 时，它提供待发布的配置。",
        "",
        "## Operator 分类",
        "",
    ]
    for category in OPERATOR_HELP_CATEGORIES:
        category_specs = tuple(spec for spec in operator_specs if spec.help.category == category)
        if not category_specs:
            continue
        lines.append(f"### {category}")
        lines.append("")
        for spec in category_specs:
            lines.append(
                f"- `lyfk {' '.join(spec.operator_path)}` — {spec.help.summary}：{spec.help.description}"
            )
        lines.append("")
    lines.extend(
        (
            "## Canonical 命令全集",
            "",
            "下列顺序就是 catalog 顺序。`VISIBLE/FIXED` 只控制 Operator 参数投影；canonical 参数",
            "始终完整可见。`query` 与 `extended` 分别使用中央 "
            f"{DEPLOYMENT_QUERY_EXTERNAL_COMMAND_TIMEOUT_SECONDS} 秒与 "
            f"{DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS} 秒单条外部命令默认预算；状态采集等",
            "命令的总预算进一步限制剩余执行时间，镜像构建等专用阶段使用各自预算。",
            "",
        )
    )
    for spec in specs:
        lines.extend(_command_lines(spec))
    return "\n".join(lines).rstrip() + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """执行 Operator CLI 命令参考的写入或漂移检查。

    参数:
        argv（Sequence[str] | None）表示可注入参数；为 ``None`` 时读取当前进程参数。

    返回:
        int: 写入成功或无漂移时为 0；目标缺失、漂移或输入输出失败时为 1。

    副作用:
        ``--write`` 原子重写生成参考；两种模式均向标准输出报告结果。
    """

    parser = argparse.ArgumentParser(description="生成或检查 LyraFlock Operator CLI 命令参考")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="写入命令参考")
    mode.add_argument("--check", action="store_true", help="检查命令参考漂移")
    arguments = parser.parse_args(argv)
    current: str | None = None
    try:
        rendered = render_operator_cli_reference()
        if arguments.write:
            write_repository_text_file(
                REPOSITORY_ROOT,
                OPERATOR_CLI_COMMAND_REFERENCE_PATH,
                rendered,
            )
        else:
            current = read_repository_text_file(
                REPOSITORY_ROOT,
                OPERATOR_CLI_COMMAND_REFERENCE_PATH,
            )
    except (OSError, ValueError) as exc:
        print_fail("Operator CLI 命令参考输入或输出")
        print_detail(str(exc))
        return 1
    if arguments.write:
        print_pass("Operator CLI 命令参考已同步")
        return 0
    if current != rendered:
        print_fail("Operator CLI 命令参考漂移")
        print_detail(OPERATOR_CLI_COMMAND_REFERENCE_PATH.as_posix())
        return 1
    print_pass("Operator CLI 命令参考无漂移")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
