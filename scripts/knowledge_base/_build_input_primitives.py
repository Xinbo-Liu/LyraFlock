"""提供知识库镜像构建输入共用的确定性身份与文件边界原语。"""

from __future__ import annotations

import hashlib
import json
import os


def sha256_bytes(value: bytes) -> str:
    """返回带算法前缀的原始字节 SHA-256 身份。

    参数:
        value（bytes）表示需要建立内容身份的精确原始字节。

    返回:
        str: ``sha256:`` 前缀与 64 位小写十六进制摘要组成的身份文本。
    """
    return "sha256:" + hashlib.sha256(value).hexdigest()


def canonical_json_bytes(value: object) -> bytes:
    """按现有镜像构建合同形成稳定、紧凑且保留浮点值的 JSON 字节。

    参数:
        value（object）表示必须可由标准 JSON 编码器序列化的构建合同值。

    返回:
        bytes: 键排序、无展示空白且保留 Unicode 的 UTF-8 JSON 字节。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def canonical_json_digest(value: object) -> str:
    """返回现有镜像构建合同 JSON 字节的带算法前缀 SHA-256 身份。

    参数:
        value（object）表示需要先稳定 JSON 编码再建立内容身份的合同值。

    返回:
        str: 稳定 JSON 字节的带 ``sha256:`` 前缀摘要。
    """
    return sha256_bytes(canonical_json_bytes(value))


def stable_file_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    """形成能检测同 inode 同长度原地改写的稳定文件快照。"""
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )
