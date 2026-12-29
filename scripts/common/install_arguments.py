"""解析知识服务与工作台安装参数，核对组合安装和静态预检条件。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from scripts.common.cli_arguments import OperationsArgumentParser


def parse_install_arguments(role: str, arguments: Sequence[str] | None = None) -> argparse.Namespace:
    """按安装角色完整解析参数，在候选选择、权限检查和任何宿主变更前结束帮助或非法调用。"""
    if role not in {"knowledge", "workbench"}:
        raise ValueError("candidate_install_role_invalid")
    parser = OperationsArgumentParser(
        prog="./lyfk instance init" if role == "workbench" else None,
        description="安装 LyraFlock Linux "
                    + ("知识服务" if role == "knowledge" else "工作台"),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", type=Path, metavar="配置路径", help="安装配置文件的绝对路径")
    if role == "workbench":
        source.add_argument("--instance-generation", type=Path, help="由 config compile 生成的本机工作台配置目录")
    parser.add_argument("--task-assets", type=Path, required=role == "knowledge",
                        help="启用知识库时必填的离线任务资产清单")
    parser.add_argument("--preflight-static", action="store_true", help="仅核对安装输入，不发布运行制品或变更服务")
    if role == "knowledge":
        parser.add_argument("--defer-finalization", action="store_true", help=argparse.SUPPRESS)
    parser.set_defaults(frontend_artifact=None, candidate_build_context=None, knowledge_config=None)
    if role == "workbench":
        parser.add_argument("--frontend-artifact", type=Path, help="工作台必填，与候选 wheel 同提交的静态页面制品")
        parser.add_argument("--candidate-build-context", type=Path, help="仅工作台安装时指定与前端同提交的构建目录")
        parser.add_argument("--knowledge-config", type=Path, help="启用知识库时指定全新安装配置")
        parser.add_argument("--admin-username", help="仅在静态预检时核对管理员账户名，不创建账户")
    parsed = parser.parse_args(arguments)
    if role == "workbench":
        if parsed.instance_generation is not None:
            parsed.config = parsed.instance_generation / "workbench.json"
        if parsed.knowledge_config is not None and parsed.task_assets is None:
            parser.exit(2, f"{parser.prog}: --knowledge-config 必须与 --task-assets 一起使用\n")
        if not parsed.preflight_static:
            if parsed.admin_username is not None:
                parser.exit(2, f"{parser.prog}: --admin-username 仅用于 --preflight-static\n")
            if parsed.candidate_build_context is not None and parsed.task_assets is not None:
                parser.exit(2, f"{parser.prog}: --candidate-build-context 仅用于 --preflight-static\n")
    return parsed
