"""通过固定宿主读取程序获取有界预览和切片、流式读取原文件，网页进程不持有 CAS 访问权限。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from agent_contracts.deployment.runtime_layout import HOST_SUDO_EXECUTABLE_PATH, WORKBENCH_PREVIEW_HELPER_PATH
from business_workbench.preview_io import MaterialContentReadError, OriginalContent
from business_workbench.upload_contracts import MAX_UPLOAD_BYTES
from host_filesystem.path_safety import has_redirect_path_component
from lyraflock_server.material_reader import PlatformMaterialReader
from lyraflock_server.native.async_process import owned_process_v1

_ORIGINAL_IO_IDLE_SECONDS = 10.0


def _preview_reader_command(helper_path: Path, space_ref: str) -> tuple[str, str]:
    """只构造已绑定实例的固定读取角色，不允许选择另一种宿主可执行程序。"""
    if not helper_path.is_absolute() or helper_path.name != WORKBENCH_PREVIEW_HELPER_PATH.name:
        raise ValueError("workbench_preview_helper_path_invalid")
    return str(helper_path), space_ref


async def _launch_reader(space_ref: str, *, helper_path: Path) -> asyncio.subprocess.Process:
    """所有读取用途复用固定 helper 与同一最小 sudo 边界。"""
    reader_command = _preview_reader_command(helper_path, space_ref)
    if has_redirect_path_component(helper_path):
        raise MaterialContentReadError("source_preview_content_unavailable")
    if sys.platform == "linux" and os.geteuid() == 0:
        return await asyncio.create_subprocess_exec(
            *reader_command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    return await asyncio.create_subprocess_exec(
        str(HOST_SUDO_EXECUTABLE_PATH),
        "-n",
        "--",
        *reader_command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )


@asynccontextmanager
async def open_original_content(space_ref: str, digest: str, *, helper_path: Path) -> AsyncIterator[OriginalContent]:
    """原件先由 helper 核完整摘要；读取与末次退出确认都有空闲期限，取消或失败都回收进程。"""
    async with owned_process_v1(_launch_reader(space_ref, helper_path=helper_path)) as process:
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(json.dumps({"purpose": "original", "items": [{"digest": digest}]}).encode())
            await process.stdin.drain()
            process.stdin.close()
            header = await asyncio.wait_for(process.stdout.readline(), timeout=_ORIGINAL_IO_IDLE_SECONDS)
            if len(header) > 256:
                raise MaterialContentReadError("source_preview_content_invalid")
            metadata = json.loads(header)
            if (
                not isinstance(metadata, dict)
                or set(metadata) != {"size_bytes", "digest"}
                or metadata["digest"] != digest
                or type(metadata["size_bytes"]) is not int
                or not 0 < metadata["size_bytes"] <= MAX_UPLOAD_BYTES
            ):
                raise MaterialContentReadError("source_preview_content_invalid")

            async def chunks() -> AsyncIterator[bytes]:
                """管道背压限制内存；短读、超额或 helper 失败不能作为完整文件成功返回。"""
                assert process.stdout is not None
                remaining = metadata["size_bytes"]
                while remaining:
                    chunk = await asyncio.wait_for(
                        process.stdout.read(min(65536, remaining)), timeout=_ORIGINAL_IO_IDLE_SECONDS)
                    if not chunk:
                        raise MaterialContentReadError("source_preview_content_unavailable")
                    remaining -= len(chunk)
                    if remaining == 0:
                        async with asyncio.timeout(_ORIGINAL_IO_IDLE_SECONDS):
                            if await process.stdout.read(1) or await process.wait() != 0:
                                raise MaterialContentReadError("source_preview_content_invalid")
                    yield chunk

            yield OriginalContent(metadata["size_bytes"], chunks())
        except (OSError, json.JSONDecodeError) as error:
            raise MaterialContentReadError("source_preview_content_unavailable") from error


async def _read_material_batch(space_ref: str, payload: dict[str, object], *, helper_path: Path) -> object:
    """同一个私有管道承担预览和分段读取；固定输出预算不随完整原文件大小增长。"""
    try:
        async with owned_process_v1(_launch_reader(space_ref, helper_path=helper_path)) as process:
            raw, _ = await asyncio.wait_for(
                process.communicate(json.dumps(payload, separators=(",", ":")).encode()), timeout=10
            )
            if process.returncode != 0 or len(raw) > 1024 * 1024:
                raise MaterialContentReadError("source_preview_content_unavailable")
            return json.loads(raw)
    except (OSError, json.JSONDecodeError) as error:
        raise MaterialContentReadError("source_preview_content_unavailable") from error


def host_material_reader(helper_path: Path) -> PlatformMaterialReader:
    """将原件流与批量请求固定到同一宿主读取角色。"""
    if not helper_path.is_absolute():
        raise ValueError("workbench_preview_helper_path_invalid")
    return PlatformMaterialReader(
        partial(_read_material_batch, helper_path=helper_path),
        partial(open_original_content, helper_path=helper_path),
    )
