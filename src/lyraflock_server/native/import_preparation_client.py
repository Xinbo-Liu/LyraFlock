"""原生部署的上传准备客户端，按已登记的实例交接原上传引用。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    HOST_SUDO_EXECUTABLE_PATH,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
)
from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
from business_workbench.management_contracts import KnowledgeManagementError
from host_filesystem.path_safety import has_redirect_path_component


def _import_preparation_command(helper_path: Path, upload_ref: str) -> tuple[str, str]:
    """沿用实例安装路径，只向固定准备角色传递原上传引用。"""
    if not helper_path.is_absolute() or helper_path.name != WORKBENCH_IMPORT_PREPARATION_HELPER_PATH.name:
        raise ValueError("workbench_import_helper_path_invalid")
    return str(helper_path), upload_ref


class LocalImportPreparation:
    """调用安装时固定的 root 准备程序，复制成功后才允许知识受理。"""

    def __init__(self, *, helper_path: Path) -> None:
        """可执行路径由已核定安装实例装配，HTTP 请求只提供上传引用。"""
        if not helper_path.is_absolute():
            raise ValueError("workbench_import_helper_path_invalid")
        self._helper_path = helper_path

    async def prepare(self, upload_ref: str) -> str:
        """交接协程拥有子进程完整生命周期；取消所有权由统一异步边界处理。"""
        return await await_owned_task(create_boundary_task(self._prepare(upload_ref)))

    async def _prepare(self, upload_ref: str) -> str:
        """断开请求也等待固定交接进程退出，受理前仍须重新验证会话。"""
        command = _import_preparation_command(self._helper_path, upload_ref)
        if has_redirect_path_component(self._helper_path):
            raise KnowledgeManagementError("upload_handoff_unavailable", 503)
        try:
            process = await asyncio.create_subprocess_exec(
                str(HOST_SUDO_EXECUTABLE_PATH),
                "-n",
                "--",
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                output, _ = await process.communicate()
            finally:
                # root helper 拥有执行截止与清理；通信失败也不能提前释放发布租约。
                await process.wait()
            if process.returncode != 0 or len(output) != 72:
                raise KnowledgeManagementError("upload_handoff_unavailable", 503)
            digest = output.decode("ascii").strip()
            if not digest.startswith("sha256:"):
                raise KnowledgeManagementError("upload_handoff_invalid", 503)
            return digest
        except (OSError, UnicodeError):
            raise KnowledgeManagementError("upload_handoff_unavailable", 503) from None
