"""上传文件格式识别及阻塞读写的取消、上下文和错误传播。"""

import asyncio
import hashlib
from pathlib import Path
from threading import Event
from typing import BinaryIO
from unittest.mock import Mock

import pytest

from business_workbench.upload_contracts import UploadRequest, new_reference
from business_workbench.upload_files import (
    UploadError,
    complete_blocking,
)
from business_workbench.uploads import (
    UploadStore,
    receive_content,
)
from tests.workbench_upload_test_support import _body

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("filename", "header"),
    [
        ("source.pdf", b"%PDF-"),
        ("source.docx", b"PK\x03\x04"),
        ("source.xlsx", b"PK\x03\x04"),
        ("source.PNG", b"\x89PNG\r\n\x1a\n"),
        ("source.jpg", b"\xff\xd8\xff"),
        ("source.jpeg", b"\xff\xd8\xff"),
    ],
)
async def test_receive_content_checks_the_registered_format(tmp_path: Path, filename: str, header: bytes) -> None:
    """按原登记类型核验分段到达的文件头；扩展名伪装成图片的压缩包不得通过。"""
    content = header + b"streamed upload"
    request = UploadRequest(operation_ref=new_reference(), expected_access_revision="1",
                            filename=filename, size_bytes=len(content))
    store = Mock(spec=UploadStore)
    upload_ref, account = new_reference(), "uploader"
    received = tmp_path / "received"
    store.begin_receive.side_effect = [(request, "accepted-receiver", received),
                                       (request, "rejected-receiver", tmp_path / "rejected")]

    assert await receive_content(store, upload_ref, account, _body(content)) is store.finish_receive.return_value
    assert received.read_bytes() == content
    other_header = b"PK\x03\x04" if header.startswith((b"\x89PNG", b"\xff\xd8")) else b"\x89PNG\r\n\x1a\n"
    with pytest.raises(UploadError, match="upload_format_mismatch"):
        await receive_content(store, upload_ref, account, _body(other_header.ljust(len(content), b"x")))
    store.finish_receive.assert_awaited_once_with(
        upload_ref, account, "accepted-receiver", "sha256:" + hashlib.sha256(content).hexdigest(),
    )
    store.fail_receive.assert_awaited_once_with(upload_ref, "rejected-receiver", "upload_format_mismatch")


@pytest.mark.parametrize("cancellations", [1, 2, 3])
@pytest.mark.parametrize("worker_fails", [False, True])
async def test_complete_blocking_keeps_file_open_until_worker_finishes(
    tmp_path: Path,
    cancellations: int,
    worker_fails: bool,
) -> None:
    """真实文件和线程按事件推进；重复取消不得先关闭线程仍在写入的句柄。"""

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        started = loop.create_future()
        finished = loop.create_future()
        release = Event()
        ordering: list[str] = []
        path = tmp_path / "inflight.bin"

        def write(stream: BinaryIO) -> int:
            loop.call_soon_threadsafe(started.set_result, None)
            try:
                release.wait()
                ordering.append("write")
                written = stream.write(b"owned-file-content")
                stream.flush()
                if worker_fails:
                    raise OSError("write_failed_after_side_effect")
                return written
            finally:
                loop.call_soon_threadsafe(finished.set_result, None)

        async def owner() -> int:
            try:
                with path.open("wb") as stream:
                    return await complete_blocking(write, stream)
            finally:
                ordering.append("close")

        task = asyncio.create_task(owner())
        try:
            await asyncio.wait_for(started, timeout=5)
            for number in range(cancellations):
                task.cancel(f"cancel_{number}")
                checkpoint = loop.create_future()
                loop.call_soon(loop.call_soon, checkpoint.set_result, None)
                await checkpoint
            still_owned = not task.done()
        finally:
            release.set()
            await asyncio.wait_for(finished, timeout=5)
            results = await asyncio.gather(task, return_exceptions=True)
        assert still_owned, "在途文件动作未退出时不得完成取消"
        assert ordering == ["write", "close"]
        assert path.read_bytes() == b"owned-file-content"
        assert isinstance(results[0], asyncio.CancelledError)

    await exercise()


async def test_complete_blocking_preserves_arguments_context_and_failure() -> None:
    """取消保护不改写位置参数、关键字参数、调用上下文和未取消时的原始异常。"""
    from contextvars import ContextVar

    request_ref: ContextVar[str] = ContextVar("request_ref", default="unset")

    def operation(value: int, *, increment: int) -> tuple[int, str]:
        return value + increment, request_ref.get()

    failure = OSError("original_failure")

    def fail() -> None:
        raise failure

    async def exercise() -> None:
        token = request_ref.set("original_request")
        try:
            assert await complete_blocking(operation, 3, increment=4) == (7, "original_request")
            with pytest.raises(OSError) as captured:
                await complete_blocking(fail)
            assert captured.value is failure
        finally:
            request_ref.reset(token)

    await exercise()
