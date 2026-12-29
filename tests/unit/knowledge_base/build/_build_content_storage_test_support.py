"""共享构建内容发布的稳定来源、材料与目标构造器。"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from knowledge_base.adapters.filesystem.content_addressed_store import (
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.domain.build.build_input import BuildInputMaterialV1

_STARTED_AT = datetime(2026, 8, 31, 0, 0, tzinfo=UTC)

def _uuid7(sequence: int) -> str:
    """生成稳定规范 UUIDv7。"""

    timestamp = 0x0198F0A12345
    value = (timestamp << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))

def _content_ref(payload: bytes) -> str:
    """返回正文的内容寻址引用。"""

    return "sha256:" + sha256(payload).hexdigest()

def _target(root: Path, content_ref: str, size_bytes: int) -> Path:
    """按冻结路径策略返回测试断言路径。"""

    location = Sha256TwoLevelContentAddressedPathPolicyV1().resolve(
        digest=content_ref,
        size_bytes=size_bytes,
    )
    return root.joinpath(*location.directory_names, location.object_name)

def _material(payload: bytes) -> BuildInputMaterialV1:
    """建立绑定当前规范正文对象的一项材料。"""

    return BuildInputMaterialV1(
        material_ref=_uuid7(20),
        source_ref=_uuid7(21),
        source_version_ref=_uuid7(22),
        source_version_digest=b"s" * 32,
        rights_effective_at=_STARTED_AT - timedelta(days=1),
        rights_expires_at=_STARTED_AT + timedelta(days=1),
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
        source_label="测试来源",
        version_label="v1",
        classification_ref="organization_private",
        canonical_document_ref=_uuid7(23),
        content_object_ref=_content_ref(payload),
        canonical_digest=b"c" * 32,
        canonical_size_bytes=len(payload),
        material_kind="prose",
        stable_locator_ref="page:1",
        material_content_digest=b"m" * 32,
        material_derivation_digest=b"d" * 32,
        material_metadata={},
        acl_policy_ref=_uuid7(24),
        acl_policy_version=1,
    )

class _StableSource:
    """为准备规范正文测试对象持有一个真实稳定描述符。"""

    def __init__(self, path: Path) -> None:
        self._descriptor = os.open(path, os.O_RDONLY)
        self._identity = os.fstat(self._descriptor)

    @property
    def descriptor(self) -> int:
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        return self._identity.st_size

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        offset = 0
        while offset < self._identity.st_size:
            chunk = os.pread(
                self._descriptor,
                min(chunk_size, self._identity.st_size - offset),
                offset,
            )
            if not chunk:
                break
            offset += len(chunk)
            yield chunk

    def verify_unchanged(self) -> None:
        current = os.fstat(self._descriptor)
        assert (
            current.st_dev,
            current.st_ino,
            current.st_mode,
            current.st_nlink,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        ) == (
            self._identity.st_dev,
            self._identity.st_ino,
            self._identity.st_mode,
            self._identity.st_nlink,
            self._identity.st_size,
            self._identity.st_mtime_ns,
            self._identity.st_ctime_ns,
        )

    def close(self) -> None:
        os.close(self._descriptor)
