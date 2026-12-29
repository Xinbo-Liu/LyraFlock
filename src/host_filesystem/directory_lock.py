"""在 Linux 目录描述符上持有共享或排他锁。"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def locked_directory(path: Path, *, shared: bool = False) -> Iterator[None]:
    """锁定调用方选定的目录，拒绝跟随末级符号链接，退出时关闭描述符。"""
    import fcntl

    descriptor = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)
