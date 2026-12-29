"""Linux Compose 部署环境文件与宿主 Secret 权限输入合同。

本模块解析部署环境文件的赋值，核对必填键与允许键，并按已启用的 Compose Secret 输出宿主文件
权限要求。完整业务配置预检由 ``scripts.operations.runtime.config_preflight`` 执行。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from scripts.operations.edge_security.runtime import (
    EdgeSecurityError,
)
from scripts.operations.edge_security.runtime import (
    parse_deployment_environment as parse_edge_deployment_environment,
)
from scripts.operations.runtime.compose_contract import (
    ComposeDeploymentContractError,
    deployment_environment_names,
    direct_secret_environment_names,
    host_secret_file_requirements,
    validate_build_repository_sources,
)


class DeploymentEnvironmentContractError(ValueError):
    """表示部署环境语法、键闭包或宿主 Secret 权限输入合同不成立。"""


def parse_deployment_environment(env_file: Path) -> dict[str, str]:
    """复用边缘运行时唯一的无执行语义 Docker Compose env 解析器。

    参数:
        env_file（Path）表示必须存在且不超过 256 KiB 的 UTF-8 文本文件。

    返回:
        dict[str, str]: 无重复的环境键和值；单/双引号仅移除最外层，不执行变量展开或转义。

    异常:
        DeploymentEnvironmentContractError: 共享解析器发现文件身份、编码、大小、行语法、键名、控制
            字符或重复键不合法时抛出。

    安全:
        语法、大小与稳定单链接文件读取只由 ``edge_security.runtime`` 维护；本边界不 ``source``
        文件、不执行命令替换、不展开 ``$``，并把脱敏错误转换为本模块异常类型。
    """

    try:
        return parse_edge_deployment_environment(env_file)
    except EdgeSecurityError as exc:
        raise DeploymentEnvironmentContractError(str(exc)) from exc


def validate_deployment_environment_keys(values: Mapping[str, str]) -> None:
    """核对 release 部署环境的必填键与允许键。

    参数:
        values（Mapping[str, str]）表示严格语法解析后的部署环境键值。

    异常:
        DeploymentEnvironmentContractError: 存在未知键、缺少必填键，或含有直接
            Secret 值键、Compose 管理键、runtime-only 键等未登记输入时抛出。

    安全不变量:
        Settings 部署元数据、Compose 输入和 Secret 绑定决定允许键。未启用的 Secret 绑定可省略其宿主
        路径键，其余键须显式提供。
    """

    direct_secret_keys = sorted(direct_secret_environment_names() & values.keys())
    if direct_secret_keys:
        raise DeploymentEnvironmentContractError(
            f"deploy/.env 包含直接 Secret 值键: {', '.join(direct_secret_keys)}"
        )
    expected_names = deployment_environment_names()
    actual_names = frozenset(values)
    missing = expected_names - actual_names
    unknown = actual_names - expected_names
    if missing or unknown:
        missing_keys = ", ".join(sorted(missing)) or "无"
        unknown_keys = ", ".join(sorted(unknown)) or "无"
        raise DeploymentEnvironmentContractError(
            f"deploy/.env 键全集不完整: 缺少 [{missing_keys}]，未登记 [{unknown_keys}]"
        )


def validate_deployment_environment(values: Mapping[str, str]) -> None:
    """校验部署环境键全集和镜像构建源安全语义。

    参数:
        values（Mapping[str, str]）表示严格语法解析后的部署环境键值。

    异常:
        DeploymentEnvironmentContractError: 键闭包、直接 Secret 约束或包仓库 URL 结构任一不成立时抛出。

    安全不变量:
        本入口在 Docker Compose 渲染前执行，不读取 Secret 文件或访问网络；包仓库错误只包含配置键和
        固定原因，不回显 URL。
    """

    validate_deployment_environment_keys(values)
    try:
        validate_build_repository_sources(values)
    except ComposeDeploymentContractError as exc:
        raise DeploymentEnvironmentContractError(str(exc)) from None


def host_secret_requirement_lines(env_file: Path) -> tuple[str, ...]:
    """校验部署 env 并生成 Shell 可消费的宿主 Secret 权限合同文本。

    参数:
        env_file（Path）表示目标 ``deploy/.env`` 或测试等价文件。

    返回:
        tuple[str, ...]: 每项为
            ``环境键<TAB>true|false<TAB>文件 owner UID<TAB>文件 owner GID<TAB>文件 mode``
            ``<TAB>max bytes<TAB>父目录 owner UID<TAB>父目录 owner GID<TAB>父目录 mode``，不包含路径
            或 Secret 内容。

    异常:
        DeploymentEnvironmentContractError: env 语法、键闭包或任一宿主路径键缺失/为空时抛出。
    """

    values = parse_deployment_environment(env_file)
    validate_deployment_environment(values)
    lines: list[str] = []
    for requirement in host_secret_file_requirements():
        if not values.get(requirement.environment_name, ""):
            raise DeploymentEnvironmentContractError(
                f"配置项 {requirement.environment_name} 不能为空"
            )
        allow_empty = "true" if requirement.allow_empty else "false"
        lines.append(
            f"{requirement.environment_name}\t{allow_empty}\t{requirement.owner_uid}\t"
            f"{requirement.owner_gid}\t{requirement.mode:03o}\t{requirement.max_bytes}\t"
            f"{requirement.parent_owner_uid}\t{requirement.parent_owner_gid}\t"
            f"{requirement.parent_mode:03o}"
        )
    return tuple(lines)


def build_parser() -> argparse.ArgumentParser:
    """构造宿主 Secret 权限合同查询参数解析器。

    返回:
        argparse.ArgumentParser: 接受必填 ``--env-file`` 的解析器。
    """

    parser = argparse.ArgumentParser(description="输出 Linux Compose 宿主 Secret 文件合同")
    parser.add_argument("--env-file", type=Path, required=True, help="目标机 deploy/.env 路径")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """输出不依赖模型提供方或业务插件装配的宿主 Secret 文件合同。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程参数。

    返回:
        int: env 与宿主 Secret 权限合同成立返回 ``0``；失败返回 ``2``。

    输出:
        每行输出一个宿主键、可空策略、文件 owner UID/GID、文件精确 mode、字节上限，以及直接父目录
        owner UID/GID 和精确 mode。输出不读取或包含 Secret 内容；失败只输出不含配置值的原因。
    """

    args = build_parser().parse_args(argv)
    try:
        lines = host_secret_requirement_lines(args.env_file)
    except DeploymentEnvironmentContractError as exc:
        print(f"部署环境合同失败: {exc}", file=sys.stderr)
        return 2
    _write_contract_lines(lines)
    return 0


def _write_contract_lines(lines: Sequence[str]) -> None:
    """以固定 UTF-8/LF 帧输出 Shell 消费的合同记录。

    参数:
        lines（Sequence[str]）表示已经通过字段与控制字符校验的合同记录；每项对应一个 Shell 输入行。

    副作用:
        直接写入标准输出的二进制缓冲区，不受 Windows 文本流 CRLF 转换影响；不补写空记录，也不输出
        Secret 内容。

    安全不变量:
        Shell 以 TAB 拆字段并以 LF 拆记录。固定二进制换行避免 Windows 宿主把最后一个数值或路径字段
        污染为带 ``\r`` 的不同值；换行规范化由本入口统一负责。
    """

    if not lines:
        return
    sys.stdout.buffer.write(("\n".join(lines) + "\n").encode("utf-8"))


if __name__ == "__main__":
    raise SystemExit(main())
