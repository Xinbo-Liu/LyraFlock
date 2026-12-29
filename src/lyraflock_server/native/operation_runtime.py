"""固定宿主入口的动作编码、进程生命周期与运行观察。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    HOST_SUDO_EXECUTABLE_PATH,
    WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
    WORKBENCH_OPERATION_HELPER_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1, background_control_units_v1
from knowledge_base.domain.governance.operation_continuation import (
    OperationBackgroundActionV1,
    OperationContinuationActionV1,
    OperationProcessingActionV1,
)
from lyraflock_server.native.async_process import owned_process_v1
from lyraflock_server.operation_dispatch import OperationCommand, OperationDispatcher


def host_operation_dispatcher(*, helper_path: Path) -> OperationDispatcher:
    """把安装清单里的固定入口绑定给同一套工作台派发和观察语义。"""
    if not helper_path.is_absolute():
        raise ValueError("workbench_operation_helper_path_invalid")

    async def exchange(command: OperationCommand, action: OperationContinuationActionV1) -> object:
        raw = await invoke_operation_helper(
            operation_arguments(action), helper_path=helper_path, inspect=command == "inspect",
        )
        if command == "inspect":
            return loads_strict_json(raw.decode("utf-8"))
        return raw.decode("ascii").strip() if raw else None

    return OperationDispatcher(exchange)


def operation_arguments(action: OperationContinuationActionV1) -> tuple[str, ...]:
    """把已决定的有限动作编码为 helper 协议；状态与原因不进入宿主参数。"""
    if isinstance(action, OperationBackgroundActionV1):
        return (next(item.unit_code for item in background_control_units_v1() if item.task_type is action.task_type),)
    if isinstance(action, OperationProcessingActionV1):
        if isinstance(action.kind, AdministrativeProcessingKindV1):
            kind = action.kind.value
        elif action.kind == "evaluation_preparation":
            kind = WORKBENCH_EVALUATION_PREPARATION_KIND_V1
        else:
            raise TypeError("operation_action_invalid")
        return (kind, action.operation_ref)
    raise TypeError("operation_action_invalid")


def _operation_helper_command(helper_path: Path, arguments: tuple[str, ...], *, inspect: bool) -> tuple[str, ...]:
    """沿用实例安装路径，只为固定操作角色编码观察或唤醒参数。"""
    if not helper_path.is_absolute() or helper_path.name != WORKBENCH_OPERATION_HELPER_PATH.name:
        raise ValueError("workbench_operation_helper_path_invalid")
    return (str(helper_path), *(("inspect",) if inspect else ()), *arguments)


async def invoke_operation_helper(arguments: tuple[str, ...], *, helper_path: Path, inspect: bool = False) -> bytes:
    """调用固定 root 入口；连接取消或超时只结束调用，已受理 systemd 操作继续执行。"""
    command = _operation_helper_command(helper_path, arguments, inspect=inspect)
    if has_redirect_path_component(helper_path):
        raise OSError("management_followup_unavailable")
    async with owned_process_v1(asyncio.create_subprocess_exec(
        str(HOST_SUDO_EXECUTABLE_PATH), "-n", "--", *command,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=4096,
    )) as process:
        async with asyncio.timeout(5):
            assert process.stdout is not None
            try:
                await process.stdout.readexactly(4097)
            except asyncio.IncompleteReadError as complete:
                raw = complete.partial
            else:
                raise OSError("management_followup_unavailable")
            await process.wait()
    if process.returncode != 0:
        raise OSError("management_followup_unavailable")
    return raw
