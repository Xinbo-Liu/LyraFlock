"""读取主机私密字节或文本前拒绝链接、多硬链接、错误所有权和过宽权限，并复核文件身份。

本模块只负责文件系统安全：拒绝符号链接/目录联接、非普通文件、多硬链接、所有权不符和过宽权限，
并通过 ``O_NOFOLLOW`` 与打开前后身份复核缩小换链竞态。它不理解 provider、Bearer 或备份密钥语义；
组合根读取文本后必须交给对应的强类型凭证对象继续校验。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Final

from app.filesystem.windows_acl import WindowsAclValidationError, validate_windows_private_file_acl
from host_filesystem.file_identity import FileStatV1, same_single_link_regular_file_v1
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path

_DEFAULT_MAX_PRIVATE_BYTES: Final[int] = 16 * 1024


class PrivateFileConfigurationError(ValueError):
    """表示私密文件路径、权限、身份或内容结构不满足安全边界。"""


def read_private_bytes(
    path: str | Path,
    *,
    purpose: str,
    allow_empty: bool = False,
    max_bytes: int = _DEFAULT_MAX_PRIVATE_BYTES,
    expected_owner_uid: int | None = None,
) -> bytes:
    """从单链接私有普通文件读取一次完整原始字节。

    参数:
        path（str | Path）表示运维显式挂载的主机或容器 Secret 文件路径。
        purpose（str）表示固定、非敏感的配置用途名称，仅用于错误定位；不得传入路径或文件内容。
        allow_empty（bool）表示是否允许空文件；可选 provider 凭证占位文件使用 ``True``。
        max_bytes（int）表示读取字节硬上限，单位为字节，必须位于 1..65536。
        expected_owner_uid（int | None）表示 root 维护已登记的 POSIX 文件属主；默认仍为当前进程。

    返回:
        bytes: 同一受控文件描述符读取的完整原始内容，不执行文本解码或换行归一化。

    异常:
        PrivateFileConfigurationError: 路径含链接/联接、文件类型或身份改变、权限过宽、ACL 无法验证、
            内容超限或未完整读取，或不允许空值时抛出。

    副作用:
        只读打开一次文件，不创建目录、不修改权限，公开错误文本不包含路径或内容。
    """

    return _read_private_bytes(path, purpose=purpose, allow_empty=allow_empty, max_bytes=max_bytes,
                               maximum_bytes=64 * 1024, expected_owner_uid=expected_owner_uid)


def read_private_configuration_bytes(
    path: str | Path, *, purpose: str, max_bytes: int = 512 * 1024, expected_owner_uid: int | None = None,
) -> bytes:
    """读取较大的受管配置文档，硬上限1MiB；凭据及操作回执仍使用原64KiB入口。"""
    return _read_private_bytes(path, purpose=purpose, allow_empty=False, max_bytes=max_bytes,
                               maximum_bytes=1024 * 1024, expected_owner_uid=expected_owner_uid)


def read_private_manifest_bytes(path: str | Path, *, purpose: str) -> bytes:
    """按私密文件的属主、权限及身份约束读取最多 16 MiB 的运维清单。"""
    limit = 16 * 1024 * 1024
    return _read_private_bytes(path, purpose=purpose, allow_empty=False, max_bytes=limit,
                               maximum_bytes=limit, expected_owner_uid=None)


def _read_private_bytes(
    path: str | Path, *, purpose: str, allow_empty: bool, max_bytes: int, maximum_bytes: int,
    expected_owner_uid: int | None,
) -> bytes:
    """所有私密文件预算共用同一身份、权限、非阻塞打开与完整读取实现。"""

    if not purpose or any(character in purpose for character in "\r\n"):
        raise PrivateFileConfigurationError("私密文件用途名称非法")
    if type(max_bytes) is not int or not 1 <= max_bytes <= maximum_bytes:
        raise PrivateFileConfigurationError(f"{purpose}读取大小上限非法")
    if expected_owner_uid is not None and (
        type(expected_owner_uid) is not int or expected_owner_uid < 0 or os.name != "posix"
        or os.geteuid() not in {0, expected_owner_uid}
    ):
        raise PrivateFileConfigurationError(f"{purpose}受管所有者声明非法")
    try:
        candidate = normalize_absolute_path(path, field_name=purpose)
    except ValueError as exc:
        raise PrivateFileConfigurationError(f"{purpose}必须是组合根冻结的绝对路径") from exc
    if has_redirect_path_component(candidate) or candidate.is_symlink():
        raise PrivateFileConfigurationError(f"{purpose}不得包含链接或目录联接")
    before = _private_regular_file_stat(candidate, purpose)
    _validate_private_file_access(candidate, before, purpose, expected_owner_uid=expected_owner_uid)
    # 非阻塞打开让预检后的 FIFO 换绑仍进入普通文件身份复核。
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(candidate, flags)
    except OSError as exc:
        raise PrivateFileConfigurationError(f"{purpose}不可读") from exc
    try:
        opened = os.fstat(descriptor)
        if not same_single_link_regular_file_v1(before, opened):
            raise PrivateFileConfigurationError(f"{purpose}在读取期间发生变化")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = -1
            content = stream.read(max_bytes + 1)
            opened_after = os.fstat(stream.fileno())
    except OSError as exc:
        raise PrivateFileConfigurationError(f"{purpose}读取失败") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(content) > max_bytes:
        raise PrivateFileConfigurationError(f"{purpose}内容超过安全上限")
    after = _private_regular_file_stat(candidate, purpose)
    if (
        len(content) != opened.st_size
        or not same_single_link_regular_file_v1(opened, opened_after)
        or not same_single_link_regular_file_v1(opened_after, after)
    ):
        raise PrivateFileConfigurationError(f"{purpose}在读取期间发生变化")
    _validate_private_file_access(candidate, after, purpose, expected_owner_uid=expected_owner_uid)
    if not content and not allow_empty:
        raise PrivateFileConfigurationError(f"{purpose}内容不能为空")
    return content


def read_private_text(
    path: str | Path,
    *,
    purpose: str,
    allow_empty: bool = False,
    max_bytes: int = _DEFAULT_MAX_PRIVATE_BYTES,
) -> str:
    """从稳定私密字节入口读取并严格解码一个 UTF-8 文本值。

    参数:
        path（str | Path）表示运维显式挂载的主机或容器 Secret 文件路径。
        purpose（str）表示固定、非敏感的配置用途名称，仅用于错误定位。
        allow_empty（bool）表示是否允许空文件或仅含末尾换行的文件代表“未配置”。
        max_bytes（int）表示读取字节硬上限，单位为字节，必须位于 1..65536。

    返回:
        str: 去除文件末尾 CR/LF 后的 UTF-8 文本；除换行外不静默修剪凭证。

    异常:
        PrivateFileConfigurationError: 私密文件不安全、内容不是 UTF-8，或解码后不允许为空时抛出。
    """

    content = read_private_bytes(
        path,
        purpose=purpose,
        allow_empty=allow_empty,
        max_bytes=max_bytes,
    )
    try:
        value = content.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise PrivateFileConfigurationError(f"{purpose}必须使用 UTF-8 编码") from exc
    if not value and not allow_empty:
        raise PrivateFileConfigurationError(f"{purpose}内容不能为空")
    return value


def _private_regular_file_stat(path: Path, purpose: str) -> os.stat_result:
    """读取且校验不跟随链接的私密文件元数据。

    参数:
        path（Path）表示已经完成路径组件检查的绝对候选路径。
        purpose（str）表示固定配置用途名称。

    返回:
        os.stat_result: 单链接普通文件的元数据快照。

    异常:
        PrivateFileConfigurationError: 文件不存在、不是普通文件或硬链接数不为一时抛出。
    """

    try:
        file_stat = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise PrivateFileConfigurationError(f"{purpose}不存在或不可检查") from exc
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
        raise PrivateFileConfigurationError(f"{purpose}必须是单链接普通文件")
    return file_stat


def _validate_private_file_access(
    path: Path, file_stat: FileStatV1, purpose: str, *, expected_owner_uid: int | None = None,
) -> None:
    """按平台校验私密文件所有权和读取授权。

    参数:
        path（Path）表示已确认无链接的文件路径。
        file_stat（FileStatV1）表示打开前文件的最小安全元数据视图。
        purpose（str）表示固定配置用途名称。

    异常:
        PrivateFileConfigurationError: POSIX mode/owner 或 Windows DACL 未能证明最小权限时抛出。
    """

    if os.name == "nt":
        try:
            validate_windows_private_file_acl(path)
        except WindowsAclValidationError as exc:
            raise PrivateFileConfigurationError(f"{purpose} Windows ACL 未通过最小权限校验") from exc
        return
    if stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise PrivateFileConfigurationError(f"{purpose}权限必须限制为仅属主可读")
    getuid = getattr(os, "getuid", None)
    owner = expected_owner_uid if expected_owner_uid is not None else getuid() if callable(getuid) else None
    if owner is not None and file_stat.st_uid != owner:
        raise PrivateFileConfigurationError(f"{purpose}必须归登记的私密文件属主所有")
