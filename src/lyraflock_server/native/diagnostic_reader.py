"""将已认证内部账户的诊断查询交给固定宿主读取器，页面不持有 journal 或宿主管理权限。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter

from agent_contracts.deployment.runtime_layout import (
    HOST_SUDO_EXECUTABLE_PATH,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
)
from agent_contracts.observability.runtime_logs import (
    RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1,
    RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1,
    RuntimeLogQueryV1,
)
from business_workbench.ports import DiagnosticQueryInvalid
from host_filesystem.path_safety import has_redirect_path_component
from lyraflock_server.native.async_process import owned_process_v1


def _diagnostic_reader_command(helper_path: Path, action: Literal["overview", "events", "export"]) -> tuple[str, str]:
    """沿用实例安装路径，只向固定诊断角色传递原查询动作。"""
    if not helper_path.is_absolute() or helper_path.name != WORKBENCH_DIAGNOSTICS_HELPER_PATH.name:
        raise ValueError("workbench_diagnostics_helper_path_invalid")
    return str(helper_path), action


class HostDiagnosticReader:
    """固定宿主帮助程序的有界只读适配，不向工作台暴露任意命令。"""

    def __init__(self, *, helper_path: Path) -> None:
        if not helper_path.is_absolute():
            raise ValueError("workbench_diagnostics_helper_path_invalid")
        self._helper = helper_path

    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1
    ) -> T:
        """宿主最多收集五秒；有界读取并在请求取消时终止子进程，日志不可读不会伪装为空。"""

        command = _diagnostic_reader_command(self._helper, action)
        if has_redirect_path_component(self._helper):
            raise OSError("diagnostics_source_unavailable")
        async with owned_process_v1(asyncio.create_subprocess_exec(
            str(HOST_SUDO_EXECUTABLE_PATH),
            "-n",
            "--",
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=65536,
        )) as process:
            assert process.stdin is not None and process.stdout is not None
            payload = json.dumps(asdict(query), default=lambda value: value.isoformat()).encode()
            async with asyncio.timeout(6):
                process.stdin.write(payload)
                await process.stdin.drain()
                process.stdin.close()
                chunks: list[bytes] = []
                size = 0
                while chunk := await process.stdout.read(65536):
                    size += len(chunk)
                    if size > RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1:
                        raise OSError("diagnostics_response_exceeds_limit")
                    chunks.append(chunk)
                code = await process.wait()
            if code == RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1:
                raise DiagnosticQueryInvalid("diagnostics_query_invalid")
            if code != 0:
                raise OSError("diagnostics_source_unavailable")
            return TypeAdapter(result_type).validate_json(b"".join(chunks))
