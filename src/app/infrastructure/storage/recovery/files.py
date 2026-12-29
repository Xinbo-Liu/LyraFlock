"""数据库无关的私密恢复目录与排他文件创建原语。"""

import os
from pathlib import Path

from app.infrastructure.storage.errors import StorageBackupConfigurationError
from host_filesystem.path_safety import normalize_absolute_path, secure_directory_inside_root


def ensure_private_directory(path: Path, *, expected_owner_uid: int | None = None) -> Path:
    """创建并校验不含链接组件且仅属主可访问的目录。

    参数:
        path（Path）表示墓碑账本、受管备份或受控临时文件所在目录。
        expected_owner_uid（int | None）由宿主已登记路径固定应用属主；仅 root 可跨属主操作。

    返回:
        Path: 权限为 ``0700`` 且属于当前进程或显式登记属主的绝对目录。

    异常:
        StorageBackupConfigurationError: 路径含重定向组件、不是目录或属主不匹配时抛出。
    """

    absolute = normalize_absolute_path(path, field_name="storage_recovery_directory")
    try:
        directory = secure_directory_inside_root(absolute, absolute, error_message="存储恢复目录不安全")
        directory_stat = directory.stat(follow_symlinks=False)
        getuid = getattr(os, "getuid", None)
        current_uid = getuid() if callable(getuid) else None
        if expected_owner_uid is not None and (
            type(expected_owner_uid) is not int or expected_owner_uid < 0
            or current_uid not in {0, expected_owner_uid}
        ):
            raise StorageBackupConfigurationError("只有 root 可核验其他已登记属主的恢复目录")
        owner_uid = current_uid if expected_owner_uid is None else expected_owner_uid
        if owner_uid is not None and directory_stat.st_uid != owner_uid:
            raise StorageBackupConfigurationError("存储恢复目录必须归当前进程属主所有")
        os.chmod(directory, 0o700)
    except StorageBackupConfigurationError:
        raise
    except (OSError, ValueError) as exc:
        raise StorageBackupConfigurationError("存储恢复目录不安全") from exc
    return directory


def open_private_exclusive(path: Path) -> int:
    """独占创建属主可读写文件并返回原始描述符。

    参数:
        path（Path）表示受控目录内当前必须不存在的高熵临时文件路径。

    返回:
        int: 以 ``0600`` 和 no-follow 语义打开的原始文件描述符，由调用方负责关闭。

    异常:
        StorageBackupConfigurationError: 路径已存在、被替换或无法独占创建时抛出。
    """

    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    if no_follow:
        flags |= no_follow
    try:
        descriptor = os.open(path, flags, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(descriptor, 0o600)
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise
    except OSError as exc:
        raise StorageBackupConfigurationError("无法独占创建存储恢复文件") from exc
