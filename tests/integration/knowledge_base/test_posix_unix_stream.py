"""Linux 真实 AF_UNIX 长路径、重复绑定保护与内核对端身份。"""

import asyncio
import os
import sys
from pathlib import Path

import pytest

from knowledge_base.adapters.execution import _posix_unix_stream as transport


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux AF_UNIX 与 procfs")
def test_control_socket_long_path_round_trip_preserves_bound_socket_and_peer_credentials(tmp_path: Path) -> None:
    """完整 Unicode 路径超过地址上限时仍真实往返，重复绑定不覆盖原 socket。"""
    parent = tmp_path / ("知识库评测隔离目录" * 6) / ("知识库评测隔离目录" * 6)
    parent.mkdir(parents=True)
    path = parent / "control.sock"
    assert len(os.fsencode(path)) > 108

    async def scenario() -> None:
        finished = asyncio.Event()

        async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """回显固定帧，并在两端关闭后完成本次连接。"""
            try:
                writer.write(await reader.readexactly(4))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                finished.set()

        server = await transport.start_posix_unix_server_v1(connected, path=path)
        identity = path.lstat()
        try:
            with pytest.raises(OSError):
                await transport.start_posix_unix_server_v1(connected, path=path)
            assert os.path.samestat(identity, path.lstat())
            async with asyncio.timeout(3):
                reader, writer = await transport.open_posix_unix_connection_v1(path)
                try:
                    assert transport.posix_unix_peer_credentials_v1(writer) == (
                        transport.PosixUnixPeerCredentialsV1(os.getpid(), os.getuid(), os.getgid())
                    )
                    writer.write(b"ping")
                    await writer.drain()
                    assert await reader.readexactly(4) == b"ping"
                finally:
                    writer.close()
                    await writer.wait_closed()
                await finished.wait()
        finally:
            server.close()
            await server.wait_closed()
            path.unlink()
        assert not path.exists()

    asyncio.run(scenario())
