"""解析、验证和渲染知识库 SHA-256 清单的纯函数。

本模块不访问文件系统，也不执行写入；输入字节身份由快照层负责，compare-and-swap（CAS，比较后交换）由发布层负责。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from scripts.common.text_identity import contains_unsafe_visible_text
from scripts.docs.knowledge_base.documents.paths import CHECKSUM_RELATIVE_PATH
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError

_CHECKSUM_PATTERN = re.compile(r"([0-9a-f]{64})  ([^\r\n]+)")
_WINDOWS_ABSOLUTE_PATTERN = re.compile(r"[A-Za-z]:.*")


def parse_checksum_manifest(source: str) -> Mapping[Path, str]:
    """解析唯一、稳定排序且只含安全 POSIX 相对路径的摘要清单。

    参数:
        source（str）表示已经严格解码的 SHA256SUMS.txt 完整文本。

    返回:
        Mapping[Path, str]: 包内相对路径到小写 SHA-256 的只读映射。
    """

    if not source or not source.endswith("\n") or "\r" in source or source.startswith("\ufeff"):
        raise KnowledgePackageError("知识库摘要清单必须是无 BOM、LF 换行且单尾随换行的 UTF-8 文本")
    lines = source.splitlines()
    if not lines or "\n\n" in source or source.endswith("\n\n"):
        raise KnowledgePackageError("知识库摘要清单不得包含空行")
    declared: dict[Path, str] = {}
    portable_owners: dict[str, str] = {}
    declared_order: list[str] = []
    for line in lines:
        match = _CHECKSUM_PATTERN.fullmatch(line)
        if match is None:
            raise KnowledgePackageError("知识库摘要行必须使用小写 SHA-256、两个空格和 POSIX 路径")
        raw_path = match.group(2)
        if (
            "\\" in raw_path
            or _WINDOWS_ABSOLUTE_PATTERN.fullmatch(raw_path) is not None
            or contains_unsafe_visible_text(raw_path)
        ):
            raise KnowledgePackageError(f"知识库摘要路径不可移植: {raw_path}")
        segments = raw_path.split("/")
        posix_path = PurePosixPath(raw_path)
        if posix_path.is_absolute() or any(segment in {"", ".", ".."} for segment in segments):
            raise KnowledgePackageError(f"知识库摘要路径不安全: {raw_path}")
        if posix_path == PurePosixPath(CHECKSUM_RELATIVE_PATH.as_posix()):
            raise KnowledgePackageError("知识库摘要清单不得登记自身")
        portable = raw_path.casefold()
        previous = portable_owners.setdefault(portable, raw_path)
        if previous != raw_path:
            raise KnowledgePackageError(f"知识库摘要路径存在大小写冲突: {previous} / {raw_path}")
        relative_path = Path(*segments)
        if relative_path in declared:
            raise KnowledgePackageError(f"知识库摘要路径重复: {raw_path}")
        declared[relative_path] = match.group(1)
        declared_order.append(raw_path)
    if declared_order != sorted(declared_order):
        raise KnowledgePackageError("知识库摘要路径未按 POSIX 相对路径稳定排序")
    return MappingProxyType(declared)


def render_checksum_manifest(
    payloads: Mapping[Path, bytes],
    content_files: Sequence[Path],
) -> str:
    """从同一稳定快照的内容字节渲染 POSIX 排序摘要。

    参数:
        payloads（Mapping[Path, bytes]）表示按包内相对路径索引的稳定原始字节。
        content_files（Sequence[Path]）表示清单需要覆盖且不含清单自身的文件固定集合。

    返回:
        str: 以 POSIX 路径排序、使用 LF 且只有一个尾随换行的摘要文本。
    """

    ordered = sorted(content_files, key=lambda path: path.as_posix())
    return "\n".join(f"{hashlib.sha256(payloads[path]).hexdigest()}  {path.as_posix()}" for path in ordered) + "\n"


def verify_manifest_payloads(
    declared: Mapping[Path, str],
    payloads: Mapping[Path, bytes],
    content_files: Sequence[Path],
) -> None:
    """要求清单恰覆盖内容文件，并逐项匹配原始字节摘要。

    参数:
        declared（Mapping[Path, str]）表示解析后的路径到声明摘要映射。
        payloads（Mapping[Path, bytes]）表示同一稳定快照中的包内原始字节。
        content_files（Sequence[Path]）表示真实内容文件固定集合和复核顺序。
    """

    if frozenset(declared) != frozenset(content_files):
        raise KnowledgePackageError("知识库摘要声明未覆盖除清单自身外的真实文件固定集合")
    for relative_path in content_files:
        actual = hashlib.sha256(payloads[relative_path]).hexdigest()
        if declared[relative_path] != actual:
            raise KnowledgePackageError(f"知识库文件摘要不一致: {relative_path.as_posix()}")
