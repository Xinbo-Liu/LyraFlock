"""把源码入口绑定到本机已安装的管理程序，安装与更新共用既有验证流程。"""

import os
import stat
import sys
from pathlib import Path

from scripts.common.candidate_wheel import decode_candidate_object, read_stable_bytes
from scripts.common.cli_arguments import OperationsArgumentParser
from scripts.common.install_arguments import parse_install_arguments
from scripts.common.install_candidate import _application_resources, _require_root_input
from scripts.common.install_candidate import main as install_candidate

_ACTIONS = {
    "bootstrap-admin": "首次创建管理员，初始密码只交付到受保护文件",
    "start": "启动当前工作台及 HTTPS 入口",
    "status": "查询当前工作台状态",
    "knowledge": "预览或确认同版知识服务接入与停用",
    "restart": "停止写入并重启当前工作台",
    "stop": "停止当前工作台和关联写入任务",
    "logs": "读取本实例的脱敏诊断",
    "model": "查看或切换已登记模型",
    "plugins": "管理本实例的工具与 MCP 插件",
}


def management_program(config: Path) -> Path:
    """只执行当前实例的固定维护入口，拒绝链接、可写父链和跨实例替换。"""
    _require_root_input(config)
    info = config.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o644 or info.st_nlink != 1:
        raise ValueError("workspace_config_invalid")
    record = decode_candidate_object(read_stable_bytes(config, maximum=65536))
    resources = _application_resources(record)
    if config != Path(resources["config_root"]) / "installation.json":
        raise ValueError("workspace_config_binding_invalid")
    helper = Path(resources["runtime_root"]) / "libexec" / "manage-workbench"
    _require_root_input(helper)
    info = helper.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o750 or info.st_nlink != 1:
        raise ValueError("workspace_management_invalid")
    body = read_stable_bytes(helper, maximum=65536).decode("utf-8")
    binding = "installation_file = Path(" + repr(str(config)) + ")"
    if (binding not in body.splitlines()
            or "from deploy.workbench_host.manage_linux import main" not in body.splitlines()
            or not body.startswith("#!/") or not body.splitlines()[0].endswith(" -IB")):
        raise ValueError("workspace_management_binding_invalid")
    return helper


def manage_instance(root: Path, arguments: list[str]) -> int:
    """提供全新安装与日常管理命令，不接收任意可执行路径或密码。"""
    if arguments and arguments[0] == "init":
        options = arguments[1:]
        if "-h" in options or "--help" in options:
            parse_install_arguments("workbench", ["--help"])
        if any(option.partition("=")[0] == "--defer-finalization" for option in options):
            print("初始化将自动完成最终核验。", file=sys.stderr)
            return 2
        return install_candidate("workbench", root, options)

    parser = OperationsArgumentParser(prog="./lyfk instance", description="安装及管理 LyraFlock 本机实例。")
    commands = parser.add_subparsers(dest="action", required=True, metavar="操作")
    commands.add_parser("init", help="全新安装工作台和知识服务")
    for name, help_text in _ACTIONS.items():
        command = commands.add_parser(name, help=help_text, description=help_text)
        command.add_argument("--config", type=Path, required=True, help="已安装实例的 installation.json 绝对路径")
        if name == "bootstrap-admin":
            command.add_argument("--admin-username", required=True, help="管理员登录名")
            command.add_argument("--admin-department-ref", required=True, help="所属部门标识")
            command.add_argument("--password-file", type=Path, required=True, help="私有目录中的新文件")
    values, more = parser.parse_known_args(arguments)
    if values.action == "bootstrap-admin":
        if more:
            parser.error("初始管理员仅接受账号、部门及私有密码交付路径")
        more = ["--admin-username", values.admin_username, "--admin-department-ref", values.admin_department_ref,
                "--password-file", str(values.password_file)]
    elif more and values.action not in {"logs", "model", "plugins", "knowledge"}:
        parser.error("该操作仅接受已安装实例路径")
    try:
        if sys.platform != "linux" or os.geteuid() != 0:
            raise ValueError("root_linux_required")
        program = management_program(values.config)
        os.execv(program, [str(program), values.action, *more])
    except (OSError, ValueError):
        print("无法核验本机管理入口。请检查 Linux 管理权限、安装路径与实例绑定。", file=sys.stderr)
        return 1
