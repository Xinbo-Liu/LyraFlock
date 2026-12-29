"""宿主按导入操作复用一个实例绑定 helper。逐幅传递已核验像素，并在取消或截止时回收。"""

import socket
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_VISUAL_RECOGNITION_HELPER_PATH
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.foundation.visual_index import VISUAL_FRAME_BYTES, VisualReading
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.execution.visual_relay import read_pixels

__all__ = ["HostVisualSession"]


class HostVisualSession:
    """按导入操作复用受信宿主 helper，持有识别连接及所属进程。"""

    def __init__(self, paths: DeploymentPathsV1) -> None:
        self.paths = paths
        self.process: subprocess.Popen[bytes] | None = None
        self.connection: socket.socket | None = None

    def _connect(self) -> socket.socket:
        if self.connection is None:
            self.paths.require_unchanged()
            helper = self.paths.host_path(Path(KNOWLEDGE_VISUAL_RECOGNITION_HELPER_PATH))
            read_trusted_root_regular_v1(helper, mode=0o750, maximum_bytes=65536)
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.process = subprocess.Popen(
                    (str(helper),), stdin=child.fileno(), stdout=child.fileno(), close_fds=True,
                )
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
            self.connection = parent
        return self.connection

    def recognize(
        self, *, request: Mapping[str, object], descriptor: int, stopping: Callable[[], bool]
    ) -> VisualReading:
        """核验密封像素后在请求期限内交换回执；会话失败时回收 helper 并返回空回执。"""
        pixels = read_pixels(descriptor, request["pixel_digest"])
        header = {k: request[k] for k in ("operation_ref", "pixel_digest", "describe", "deadline")}
        header.update(deployment_identity=self.paths.input_identity(), size=len(pixels))
        deadline = int(str(request["deadline"])) / 1e9

        def remaining() -> float:
            seconds = deadline - time.clock_gettime(time.CLOCK_BOOTTIME)
            if stopping() or seconds <= 0:
                raise TimeoutError("visual_session_expired")
            return min(0.25, seconds)

        try:
            sock = self._connect()
            # 分段写入受背压约束，宿主关闭时同步回收当前 helper。
            for payload in (canonical_json_bytes_v1(header) + b"\n", pixels):
                pending = memoryview(payload)
                while pending:
                    sock.settimeout(remaining())
                    try:
                        count = sock.send(pending)
                    except TimeoutError:
                        continue
                    if not count:
                        raise EOFError
                    pending = pending[count:]
            response = bytearray()
            while not response.endswith(b"\n"):
                sock.settimeout(remaining())
                try:
                    part = sock.recv(min(8192, VISUAL_FRAME_BYTES + 1 - len(response)))
                except TimeoutError:
                    continue
                if not part or len(response) + len(part) > VISUAL_FRAME_BYTES:
                    raise EOFError
                response.extend(part)
            return VisualReading.from_object(loads_strict_json(response.decode("utf-8")))
        except (EOFError, OSError, ValueError, RuntimeError):
            self.close()
            return VisualReading()

    def close(self) -> None:
        """关闭识别连接，终止未退出的 helper 并等待其回收。"""
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process = None
