"""通过仅有输入和输出管道的短命进程读取私有文件。排队与解析共用期限，退出前回收所属进程与管道。"""

import asyncio
import struct
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from agent_contracts.foundation.document_media import DOCUMENT_HEADER_MAX, DOCUMENT_OUTPUT_MAX, DocumentPage
from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow

_PAGE = TypeAdapter(DocumentPage)
_WORKER = Path(__file__).resolve().parents[2] / "workers" / "visual_document_once.py"


class IsolatedDocumentReader:
    """在并发名额和统一期限内持有单次文档解析进程及其管道。"""

    def __init__(self) -> None:
        self._capacity = asyncio.Semaphore(2)

    async def read(
        self,
        source: AsyncIterator[bytes],
        *,
        kind: str,
        page: int,
        image: int,
        offset: int,
        render: bool,
        deadline: datetime,
    ) -> tuple[DocumentPage, bytes]:
        """返回选定页或部件的材料与图像，异常或取消后完成所属进程回收。"""
        seconds = min(30.0, (deadline - datetime.now(UTC)).total_seconds())
        if seconds <= 0 or sys.platform != "linux":
            return DocumentPage((), 0, 0, limitations=("当前无法取得隔离文档解析进程。",)), b""
        async with asyncio.timeout(seconds), self._capacity:
            creation = create_boundary_task(asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-B",
                str(_WORKER),
                kind,
                str(page),
                str(image),
                str(offset),
                str(int(render)),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd="/",
                env={},
                close_fds=True,
            ))
            try:
                process = await await_owned_task(creation)
                assert process.stdin is not None and process.stdout is not None
                # 子进程先读完一份原件才写材料，发送结束后互不等待对方的下一段。
                async for part in source:
                    process.stdin.write(part)
                    await process.stdin.drain()
                process.stdin.close()
                length = struct.unpack(">I", await process.stdout.readexactly(4))[0]
                if length > DOCUMENT_HEADER_MAX:
                    raise ValueError("document_header_limit")
                result = _PAGE.validate_json(await process.stdout.readexactly(length))
                encoded = bytearray()
                while piece := await process.stdout.read(64 * 1024):
                    if 4 + length + len(encoded) + len(piece) > DOCUMENT_OUTPUT_MAX:
                        raise ValueError("document_image_limit")
                    encoded.extend(piece)
                if await process.wait() != 0 or bool(encoded) != (result.image_type is not None):
                    raise ValueError("document_output_incomplete")
                return result, bytes(encoded)
            except BaseException as failure:
                if creation.cancelled() or creation.exception() is not None:
                    raise
                process = creation.result()
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                # 先终止写入方，再排空管道和回收；等待者再次取消不能提前释放解析名额。
                cleanup = create_boundary_task(process.communicate())
                try:
                    await await_owned_task(cleanup)
                except asyncio.CancelledError:
                    cleanup.result()
                    if preserve_boundary_control_flow(failure) is None:
                        raise
                raise
