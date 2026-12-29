"""在宿主管理的目录中原子替换已验证属主和权限的配置文件。"""

import os
import stat
import tempfile
from pathlib import Path

from host_filesystem.durability import fsync_directory


def replace_file(path: Path, raw: bytes, mode: int, *, uid: int = 0, gid: int = 0) -> None:
    """在已绑定的 root 目录内持久替换受控文件；等价内容复用原 inode 并确认目录持久性。"""
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValueError("配置发布目录不是规范绝对路径")
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("配置发布目录可被其他用户修改")
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_gid != gid
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != mode):
            raise ValueError("配置发布目标属主、权限或绑定无效")
        if path.read_bytes() == raw:
            fsync_directory(path.parent)
            return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
    fsync_directory(path.parent)
