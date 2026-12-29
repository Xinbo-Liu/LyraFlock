"""稳定读取一次性受控工作容器的 root 预置运行绑定文件。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from agent_contracts.knowledge.primitives import KnowledgeContractError
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1

__all__ = ["read_worker_runtime_binding_file_v1"]

_MAXIMUM_BYTES = 65_536


def read_worker_runtime_binding_file_v1(path: Path) -> bytes:
    """用同一句柄读取工作容器固定 UID/GID 的单链接 0400 绑定。

    非阻塞打开避免等待 FIFO 写端，文件类型仍必须为普通文件；打开、读取和关闭失败
    统一映射为运行绑定错误。完整读取后复核 EOF、名字与共享快照中的稳定元数据。
    本入口不锁定其他进程写入，不验证祖先目录或绑定字节的业务内容。

    参数:
        path（Path）表示工作容器内由启动器预置的运行绑定文件绝对路径。

    返回:
        bytes: 从同一描述符读取、预期长度及前后身份快照检查通过的完整绑定字节。
    """

    if os.name != "posix" or not isinstance(path, Path) or not path.is_absolute():
        raise KnowledgeContractError("工作容器运行绑定不可用")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(descriptor)
            named = os.stat(path, follow_symlinks=False)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_uid != IMPORT_BUILD_WORKER_UID_V1
                or before.st_gid != IMPORT_BUILD_WORKER_GID_V1
                or stat.S_IMODE(before.st_mode) != 0o400
                or not 0 < before.st_size <= _MAXIMUM_BYTES
                or not same_file_snapshot_v1(before, named)
            ):
                raise OSError("binding identity")
            chunks: list[bytes] = []
            remaining = before.st_size
            while remaining:
                chunk = os.read(descriptor, min(_MAXIMUM_BYTES, remaining))
                if not chunk:
                    raise OSError("binding truncated")
                chunks.append(chunk)
                remaining -= len(chunk)
            if os.read(descriptor, 1):
                raise OSError("binding grew")
            after = os.fstat(descriptor)
            named_after = os.stat(path, follow_symlinks=False)
            if not same_file_snapshot_v1(before, after) or not same_file_snapshot_v1(after, named_after):
                raise OSError("binding changed")
            return b"".join(chunks)
        finally:
            os.close(descriptor)
    except OSError:
        raise KnowledgeContractError("工作容器运行绑定不可用") from None
