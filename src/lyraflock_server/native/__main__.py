"""先解析无状态命令，再按动作加载工作台实例或本机账号管理资源。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from app.composition.workbench.installation import WorkbenchInstallation


_ACCOUNT_FAILURE_TEXT = {
    "interactive_terminal_required": "需要在本机终端输入密码，请在终端重新运行命令。",
    "password_confirmation_mismatch": "两次输入的密码不一致，请重新输入。",
    "password_length_invalid": "密码须为 15 至 256 个字符，请重新输入。",
    "username_invalid": "账户名须为 1 至 64 个可显示字符，且首尾不能有空格，请重新输入。",
    "account_not_initialized": "尚未创建管理员账户；请通过宿主受管 bootstrap-admin 创建。",
}


class _InstanceParser(argparse.ArgumentParser):
    """错误只提示用法，不将配置路径或未识别的参数写入日志。"""

    def format_help(self) -> str:
        """对齐实例维护工具的中文用法标题。"""
        return super().format_help().replace("usage:", "用法:", 1)

    def error(self, message: str) -> NoReturn:
        """提示查看可用参数，忽略可能含敏感值的解析器消息。"""
        self.exit(2, "实例命令参数无效，请使用 --help 查看可用选项。\n")


def _parser() -> argparse.ArgumentParser:
    """只接受配置路径与固定动作，不提供明文密码参数或任意命令入口。"""
    parser = _InstanceParser(
        prog="python -m lyraflock_server.native", add_help=False, allow_abbrev=False,
        description="启动工作台、重置指定账号的密码或查看安装配置",
    )
    parser._positionals.title = "命令"
    parser._optionals.title = "选项"
    parser.add_argument("-h", "--help", action="help", help="显示帮助并退出")
    parser.add_argument("--config", type=Path, required=True, metavar="配置路径", help="绝对安装配置路径")
    parser.add_argument("action", choices=("serve", "reset-password", "show-config"),
                        help="启动服务、重置密码或查看配置")
    return parser


def _read_password() -> str:
    """从本机终端读取两次隐藏密码；禁止非交互管道输入。"""
    import getpass
    import secrets

    from business_workbench.accounts import AccountError

    if not sys.stdin.isatty():
        raise AccountError("interactive_terminal_required", 422)
    password = getpass.getpass("新密码（15 至 256 字符）: ")
    confirmation = getpass.getpass("再次输入密码: ")
    if not secrets.compare_digest(password.encode(), confirmation.encode()):
        raise AccountError("password_confirmation_mismatch", 422)
    return password


def main() -> int:
    """按安装配置启动单个 Web 进程，账户操作完成后立即退出。"""
    args = _parser().parse_args()
    try:
        return _execute(args)
    except Exception as error:
        if args.action != "serve":
            raise
        # 覆盖安装读取、配置编译和 Web 装配；logger 尚未建立时也不能向 journal 输出原始堆栈。
        from agent_contracts.observability.failure_location import write_failure_location_v1

        write_failure_location_v1(error)
        return 1


def _execute(args: argparse.Namespace) -> int:
    """只有 serve 要求前端身份；账户恢复和配置查看不依赖页面制品健康。"""
    from app.composition.workbench.installation import load_bound_installation

    installation = load_bound_installation(args.config, require_frontend_identity=args.action == "serve")
    if args.action == "show-config":
        import json

        print(json.dumps(installation.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0
    if sys.platform != "linux":
        raise ValueError("工作台服务及账户管理命令仅支持隔离 Linux 环境")
    if os.geteuid() == 0:
        raise ValueError("请以工作台专用非 root 用户执行此命令")
    from lyraflock_server.native.runtime_lease import workbench_writer_lease

    with workbench_writer_lease(args.config):
        return _run_action(installation, args.action)


def _run_action(installation: WorkbenchInstallation, action: str) -> int:
    """共享租约覆盖密码恢复和 Web 进程的全部资源生命周期。"""
    if action == "reset-password":
        from asyncio import run

        from business_workbench.accounts import AccountError

        try:
            run(_reset_password(installation))
            print("密码已重置，该账号的全部会话已撤销。")
            return 0
        except AccountError as error:
            explanation = _ACCOUNT_FAILURE_TEXT.get(error.reason, "请检查本机账户状态后重试。")
            print(f"账户操作未完成：{explanation}（代码：{error.reason}）", file=sys.stderr)
            return 1
    from lyraflock_server.combined_application import serve_application
    from lyraflock_server.native.workbench_ports import native_workbench_ports

    platform = native_workbench_ports(installation)
    serve_application(installation, platform=platform, host=installation.listen_host, port=installation.listen_port)
    return 0


async def _reset_password(installation: WorkbenchInstallation) -> None:
    """本机交互只选择账号；密码计算在事务外，恢复事务完成后关闭自身连接池。"""
    from asyncio import to_thread

    from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
    from business_workbench.accounts import AccountError, hash_password
    from lyraflock_server.native.application_database import open_account_store
    if not sys.stdin.isatty():
        raise AccountError("interactive_terminal_required", 422)
    username = input("需要重置的账号名: ")
    encoded = await await_owned_task(create_boundary_task(to_thread(hash_password, _read_password())))
    async with open_account_store(installation) as accounts:
        account = await accounts.account_by_username(username)
        await accounts.replace_password(encoded, account_ref=account.account_ref)


if __name__ == "__main__":
    raise SystemExit(main())
