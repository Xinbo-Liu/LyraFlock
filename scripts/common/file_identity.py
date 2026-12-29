"""判定文件系统路径是否为符号链接、junction 或 Windows reparse point。"""

from __future__ import annotations

import os
import stat
from pathlib import Path


def is_filesystem_link_or_reparse_point(path: Path, *, metadata: os.stat_result | None = None) -> bool:
    """判断现存路径是否为符号链接、junction 或其他 Windows reparse point。

    参数:
        path（Path）表示等待检查的文件系统路径；路径不存在视为非链接。
        metadata（os.stat_result | None）表示调用方本次 lstat 已取得的同一节点快照，避免重复探针。

    返回:
        bool: 任一链接或 reparse point 探针命中时为真。
    """

    try:
        status = os.lstat(path) if metadata is None else metadata
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(status.st_mode):
        return True
    # lstat 的 reparse 属性同时覆盖 junction 与符号链接；再次调用 pathlib 探针只会重复系统调用。
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attributes = getattr(status, "st_file_attributes", 0)
    return bool(reparse_flag and file_attributes & reparse_flag)


__all__ = ("is_filesystem_link_or_reparse_point",)
