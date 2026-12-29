"""解释原来源清单的实际文件位置；不授予目录能力或证明备份已经完成。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1

if TYPE_CHECKING:
    from knowledge_base.domain.governance.control import BackupInventoryCaptureV1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def backup_cas_relative_path_v1(*, space_ref: str, digest: str) -> str:
    """按既有两级摘要策略形成内容根下唯一 CAS 位置。

    参数:
        space_ref（str）表示实际来源所属的规范 UUIDv7 空间。
        digest（str）表示原目录登记的完整带前缀 SHA-256。

    返回:
        str: 相对固定 `/srv/lyraflock-kb` 根的 CAS 文件位置。
    """
    _require_digest(digest)
    value = digest[7:]
    return f"cas/{canonical_space_cas_leaf_v1(space_ref)}/sha256/{value[:2]}/{value[2:4]}/{value}"


@dataclass(frozen=True, slots=True)
class BackupSourceFileV1:
    """清单已有三个文件字段的内存投影，不持有打开文件或永久校验结论。"""

    relative_path: str
    sha256: str
    size_bytes: int

    def __post_init__(self) -> None:
        """拒绝无法定位、摘要不规范及非正精确字节长度。"""
        _require_digest(self.sha256)
        if (
            not isinstance(self.relative_path, str)
            or self.relative_path.startswith("/") or "\\" in self.relative_path
            or any(part in {"", ".", ".."} for part in self.relative_path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in self.relative_path)
            or type(self.size_bytes) is not int or not 0 < self.size_bytes <= (1 << 53) - 1
        ):
            raise KnowledgeContractError("backup_source_file_identity_invalid")


def source_inventory_member_files_v1(member: Mapping[str, object]) -> tuple[BackupSourceFileV1, ...]:
    """核对原成员路径与空间、包和摘要绑定，并保留全部实际发布副本。

    参数:
        member（Mapping[str, object]）表示由原 SourceInventoryV1 字段校验器检查的单个来源对象。

    返回:
        tuple[BackupSourceFileV1, ...]: 原 CAS、导入清单及规范成员，重复物理位置必须身份相等。
    """
    space = require_uuidv7_v1(member.get("space_ref"), field_name="space_ref")
    package = require_uuidv7_v1(member.get("import_package_ref"), field_name="import_package_ref")
    original = _file(member, "cas_relative_path", "source_object_sha256", "source_object_size_bytes")
    if original.relative_path != backup_cas_relative_path_v1(space_ref=space, digest=original.sha256):
        raise KnowledgeContractError("backup_source_cas_path_mismatch")
    manifest = _file(member, "manifest_relative_path", "manifest_sha256", "manifest_size_bytes")
    if manifest.relative_path != f"manifests/{package}.json":
        raise KnowledgeContractError("backup_source_manifest_path_mismatch")
    raw = member.get("canonical_members")
    if not isinstance(raw, list | tuple):
        raise KnowledgeContractError("backup_source_canonical_members_invalid")
    files = [original, manifest]
    previous: bytes | None = None
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != {
            "canonical_relative_path", "canonical_sha256", "canonical_size_bytes",
        }:
            raise KnowledgeContractError("backup_source_canonical_member_invalid")
        entry = _file(item, "canonical_relative_path", "canonical_sha256", "canonical_size_bytes")
        parts = entry.relative_path.split("/")
        digest = entry.sha256[7:]
        if parts[0] == "cas":
            valid = entry.relative_path == backup_cas_relative_path_v1(space_ref=space, digest=entry.sha256)
        elif len(parts) == 8 and parts[0] == "canonical":
            require_uuidv7_v1(parts[2], field_name="knowledge_version_ref")
            require_uuidv7_v1(parts[3], field_name="attempt_ref")
            valid = parts[1] == space and parts[4:] == ["sha256", digest[:2], digest[2:4], digest]
        else:
            valid = False
        if not valid:
            raise KnowledgeContractError("backup_source_canonical_path_mismatch")
        key = entry.relative_path.encode("utf-8")
        if previous is not None and key <= previous:
            raise KnowledgeContractError("backup_source_canonical_order_invalid")
        previous = key
        files.append(entry)
    return _merge(files)


def source_inventory_files_v1(members: Sequence[Mapping[str, object]]) -> tuple[BackupSourceFileV1, ...]:
    """按原物理位置去重；同空间共享摘要不重复读取，不合并不同发布副本。

    参数:
        members（Sequence[Mapping[str, object]]）表示原捕获规范字节解码后的完整来源成员集合。

    返回:
        tuple[BackupSourceFileV1, ...]: 按 UTF-8 路径排序的完整实际文件集合。
    """
    return _merge([entry for member in members for entry in source_inventory_member_files_v1(member)])


@dataclass(frozen=True, slots=True)
class BackupImportManifestV1:
    """从已持久备份身份读取的原包字节；文件摘要不等于包的自排除业务摘要。"""

    import_package_ref: str
    canonical_bytes: bytes

    def __post_init__(self) -> None:
        """保留原字节并拒绝超出既有导入清单上限的值。"""
        require_uuidv7_v1(self.import_package_ref, field_name="import_package_ref")
        if not isinstance(self.canonical_bytes, bytes) or not 0 < len(self.canonical_bytes) <= 16_777_216:
            raise KnowledgeContractError("backup_import_manifest_bytes_invalid")

    @property
    def file(self) -> BackupSourceFileV1:
        """返回对完整原文件字节求摘要形成的既有清单三字段。

        返回:
            BackupSourceFileV1: 用于逐项匹配已捕获 manifest 身份的文件投影。
        """
        return BackupSourceFileV1(
            f"manifests/{self.import_package_ref}.json",
            "sha256:" + hashlib.sha256(self.canonical_bytes).hexdigest(), len(self.canonical_bytes),
        )


@dataclass(frozen=True, slots=True)
class BackupImportManifestsV1:
    """同已落库操作读取的原包集合，复用备份引用和原来源清单摘要。"""

    backup_set_ref: str
    source_inventory_digest: bytes
    manifests: tuple[BackupImportManifestV1, ...]

    def __post_init__(self) -> None:
        """固定返回类型并拒绝重复包，不把缺少包默认为空文件。"""
        require_uuidv7_v1(self.backup_set_ref, field_name="backup_set_ref")
        if not isinstance(self.source_inventory_digest, bytes) or len(self.source_inventory_digest) != 32:
            raise KnowledgeContractError("backup_manifest_source_digest_invalid")
        if not isinstance(self.manifests, tuple) or any(
            not isinstance(item, BackupImportManifestV1) for item in self.manifests
        ):
            raise KnowledgeContractError("backup_manifest_set_invalid")
        refs = [item.import_package_ref for item in self.manifests]
        if refs != sorted(set(refs)):
            raise KnowledgeContractError("backup_manifest_set_order_invalid")

    def verify_for(self, capture: BackupInventoryCaptureV1) -> tuple[BackupSourceFileV1, ...]:
        """只匹配原捕获的全部文件身份；不从包声明重建或补齐数据库清单。

        参数:
            capture（BackupInventoryCaptureV1）表示同一备份原已规范化的来源清单。

        返回:
            tuple[BackupSourceFileV1, ...]: 包集合完全一致时返回原清单全部物理文件。
        """
        if (self.backup_set_ref != capture.backup_set_ref or self.source_inventory_digest
                != hashlib.sha256(capture.source_inventory_canonical_bytes).digest()):
            raise KnowledgeContractError("backup_manifest_capture_mismatch")
        # 原 bytes 是构造时冻结的真源，不能再次消费其可变 Mapping 输入。
        document = json.loads(capture.source_inventory_canonical_bytes)
        files = source_inventory_files_v1(document["members"])
        expected = tuple(item for item in files if item.relative_path.startswith("manifests/"))
        if expected != tuple(item.file for item in self.manifests):
            raise KnowledgeContractError("backup_manifest_members_mismatch")
        return files


def _file(value: Mapping[str, object], path: str, digest: str, size: str) -> BackupSourceFileV1:
    """读取指定原字段；不把错误类型通过 str/int 转换成合法清单。"""
    raw_path, raw_digest, raw_size = value.get(path), value.get(digest), value.get(size)
    if not isinstance(raw_path, str) or not isinstance(raw_digest, str) or type(raw_size) is not int:
        raise KnowledgeContractError("backup_source_file_fields_invalid")
    return BackupSourceFileV1(raw_path, raw_digest, raw_size)


def _require_digest(value: str) -> None:
    """拒绝没有算法前缀或非小写完整 SHA-256 的来源身份。"""
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise KnowledgeContractError("backup_source_digest_invalid")


def _merge(files: Sequence[BackupSourceFileV1]) -> tuple[BackupSourceFileV1, ...]:
    """只合并同路径且摘要、长度完全相等的真实文件。"""
    by_path: dict[str, BackupSourceFileV1] = {}
    for item in files:
        previous = by_path.setdefault(item.relative_path, item)
        if previous != item:
            raise KnowledgeContractError("backup_source_shared_path_identity_conflict")
    return tuple(by_path[path] for path in sorted(by_path, key=lambda value: value.encode("utf-8")))
