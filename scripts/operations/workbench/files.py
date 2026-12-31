"""原生和容器单机安装共用的包位置、规范路径与独占文件写入。"""

import os
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[3]  # 安装包将操作模块放在包根 scripts/ 下


def absolute(path: Path) -> Path:
    """不解析别名。挂载和 systemd 属性仅使用规范的本机路径。"""
    if (not path.is_absolute() or path == Path("/") or not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path))
            or path.resolve() != path or path.anchor != "/"):
        raise ValueError("请使用无链接、无空格的绝对路径")
    return path


def private_file(path: Path, data: bytes, *, owner: int = 0, mode: int = 0o600) -> None:
    """单次创建，文件归属在交给服务前固定。"""
    # 文件可见的第一刻即限制为仅属主访问，不依赖调用进程的 umask。
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fchown(stream.fileno(), owner, owner)
        os.fsync(stream.fileno())
