"""定义部署构建与 release 输入共享的仓库相对 POSIX 路径合同。"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TypeGuard

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def is_canonical_deployment_repository_path(value: object) -> TypeGuard[str]:
    """判断未信任值是否为静态、非根且不可逃逸的仓库相对路径。

    参数:
        value（object）表示来自部署合同、Docker 元数据或 release 输入的未信任路径值。

    返回:
        TypeGuard[str]: 仅当值为规范 POSIX 相对路径，且不含根、父级、变量、通配符、反斜杠或
            控制字符时收窄为字符串并返回真；本检查不解析文件系统存在性。
    """

    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or ":" in value
        or "$" in value
        or any(marker in value for marker in ("*", "?", "[", "]", "\\"))
        or _CONTROL_CHARACTERS.search(value) is not None
    ):
        return False
    path = PurePosixPath(value)
    return (
        bool(path.parts)
        and not path.is_absolute()
        and path.as_posix() == value
        and value not in {".", ".."}
        and not value.startswith("//")
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


__all__ = ("is_canonical_deployment_repository_path",)
