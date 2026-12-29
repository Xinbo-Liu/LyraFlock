"""验证 Linux 目录锁的共享读、排他写和异常释放。"""

import os
import sys
from pathlib import Path

import pytest

from host_filesystem.directory_lock import locked_directory

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="使用 Linux 目录描述符和 flock 核对实际锁竞争"),
]


@pytest.mark.parametrize("shared", (False, True))
def test_directory_lock_blocks_competitors_and_releases_on_error(tmp_path: Path, shared: bool) -> None:
    import fcntl

    other = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(RuntimeError, match="inside lock"), locked_directory(tmp_path, shared=shared):
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if shared:
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(other, fcntl.LOCK_UN)
            else:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            raise RuntimeError("inside lock")
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(other)


def test_directory_lock_rejects_symlink(tmp_path: Path) -> None:
    linked = tmp_path / "alias"
    linked.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError), locked_directory(linked):
        pytest.fail("目录锁跟随了符号链接")
