"""提供受控目录项变更的跨平台耐久化原语。

调用方负责先限定目录边界并完成创建、替换、重命名或删除；本模块只在 POSIX 通过不跟随链接的目录
描述符提交既有目录项变更。Windows 缺少可移植的等价目录句柄语义，因此保持无副作用返回。
"""

from __future__ import annotations

import os
from pathlib import Path


def fsync_directory(directory: Path) -> None:
    """持久化调用方已经提交的受控目录项变更。

    参数:
        directory（Path）表示已由调用方验证边界、需要确认目录项持久性的目录。

    异常:
        OSError: POSIX 目录不能以禁止跟随链接的方式打开、同步或关闭时原样传播。

    平台语义:
        POSIX 打开目录描述符并执行 ``fsync``；Windows 不执行额外调用。函数不验证父目录链、owner、
        mode 或业务事务所有权，也不代替 no-replace 发布原语内部的提交点同步。
    """

    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = ["fsync_directory"]
