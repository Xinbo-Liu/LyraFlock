"""复核正式插件配置目录的宿主身份，保证根控原子轮换与 backend 只读访问共存。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from deploy.host_file_security import validate_root_exclusive_directory_chain


def require_plugin_configuration_files(path: Path) -> int:
    """只检查文件元数据，拒绝链接、运行用户可替换目录及不可读凭证，不读取秘密正文。"""
    if not path.is_absolute() or path.name != "plugins.json" or path.resolve(strict=True) != path:
        raise ValueError("plugin_configuration_host_path_invalid")
    validate_root_exclusive_directory_chain(path.parent, set())
    directories = [path.parent]
    secret_root = path.parent / "secrets"
    files = [path]
    if secret_root.exists() or secret_root.is_symlink():
        directories.append(secret_root)
        files.extend(secret_root.iterdir())
    for directory in directories:
        metadata = directory.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if not stat.S_ISDIR(metadata.st_mode) or directory.resolve(strict=True) != directory:
            raise ValueError("plugin_configuration_directory_invalid")
        if os.name == "posix" and (
            metadata.st_uid != 0 or mode & 0o022
            or not (mode & 0o005 == 0o005 or metadata.st_gid == RUNTIME_GID and mode & 0o050 == 0o050)
        ):
            raise ValueError("plugin_configuration_directory_permissions_invalid")
    for file in files:
        metadata = file.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or file.resolve(strict=True) != file
            or not 0 < metadata.st_size <= (512 * 1024 if file == path else 8192)
        ):
            raise ValueError("plugin_configuration_file_invalid")
        if os.name == "posix" and (
            metadata.st_uid != RUNTIME_UID or metadata.st_gid != RUNTIME_GID
            or stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}
        ):
            raise ValueError("plugin_configuration_file_permissions_invalid")
    return len(files)
