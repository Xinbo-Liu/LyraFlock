"""数据库恢复时间线之外的加密撤权事实；先发布治理事实，再改变业务投影。"""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.filesystem.atomic_publish import publish_file_no_replace
from app.infrastructure.async_io import BlockingIoRunnerPort, blocking_io_resource
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.file_safety import validated_regular_file
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.files import ensure_private_directory, open_private_exclusive
from app.infrastructure.storage.recovery.tombstone_ledger import exclusive_tombstone_ledger_update
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import read_exact_regular_file_v1

_MAGIC = b"LYFKREV1"
_MAXIMUM = 32 * 1024 * 1024


def _binding_object(binding: ApplicationKnowledgeDeletionBindingV1) -> dict[str, Any]:
    value = asdict(binding)
    value["effective_at"] = binding.effective_at.isoformat(timespec="microseconds")
    return value


@dataclass(frozen=True, slots=True)
class RevocationFacts:
    """database_id 表示恢复沿用的数据库谱系，实例位置可以改变，治理事实不能倒退。"""

    database_id: str
    storage_generation: str
    revision: int
    entries: tuple[ApplicationKnowledgeDeletionBindingV1, ...]

    def canonical_bytes(self) -> bytes:
        """序列化数据库谱系、账本修订及撤权事实的稳定字节。"""
        return canonical_json_bytes_v1({
            "version": 1, "database_id": self.database_id, "storage_generation": self.storage_generation,
            "revision": self.revision, "entries": [_binding_object(item) for item in self.entries],
        })

    @property
    def digest(self) -> str:
        """返回当前规范账本的 SHA-256 身份，不代替持久文件核验。"""
        return "sha256:" + hashlib.sha256(self.canonical_bytes()).hexdigest()


def read_revocation_facts(path: Path, key: bytes, *, database_id: str, storage_generation: str) -> RevocationFacts:
    """有界读取稳定普通文件并认证当前账本；缺失文件绝不解释为空撤权集。"""
    file = validated_regular_file(path, purpose="PostgreSQL 外部撤权账本")
    try:
        metadata = file.lstat()
        raw = read_exact_regular_file_v1(
            file, owner_uid=metadata.st_uid, owner_gid=metadata.st_gid,
            mode=stat.S_IMODE(metadata.st_mode), maximum_bytes=_MAXIMUM + 36,
        )
    except OSError as error:
        raise StorageBackupIntegrityError("撤权账本读取失败") from error
    if len(raw) <= 36 or raw[:8] != _MAGIC:
        raise StorageBackupIntegrityError("撤权账本格式无效")
    try:
        payload = AESGCM(key).decrypt(raw[8:20], raw[20:], _MAGIC)
        value = loads_strict_json(payload.decode("utf-8"))
        if not isinstance(value, dict) or set(value) != {
            "version", "database_id", "storage_generation", "revision", "entries",
        } or (value["version"], value["database_id"], value["storage_generation"]) != (
            1, database_id, storage_generation,
        ):
            raise ValueError("identity")
        items = value["entries"]
        if (not isinstance(items, list) or type(value["revision"]) is not int
                or value["revision"] != len(items)):
            raise ValueError("revision")
        bindings: list[ApplicationKnowledgeDeletionBindingV1] = []
        for item in items:
            if not isinstance(item, dict) or item.get("schema_version") != 1:
                raise ValueError("entry")
            fields = dict(item)
            fields.pop("schema_version")
            fields["effective_at"] = datetime.fromisoformat(fields["effective_at"])
            bindings.append(ApplicationKnowledgeDeletionBindingV1(**fields))
        if len({item.obligation_ref for item in bindings}) != len(bindings):
            raise ValueError("duplicate")
        facts = RevocationFacts(database_id, storage_generation, value["revision"], tuple(bindings))
        if facts.canonical_bytes() != payload:
            raise ValueError("canonical")
        return facts
    except (ValueError, TypeError, KeyError, InvalidTag) as error:
        raise StorageBackupIntegrityError("撤权账本认证、身份或规范字段校验失败") from error


def write_revocation_facts(path: Path, key: bytes, facts: RevocationFacts, *, initialize: bool = False) -> None:
    """调用方持外部锁；加密、文件同步和原子发布全部成功才推进事实高水位。"""
    parent = ensure_private_directory(path.parent)
    target = parent / path.name
    payload = facts.canonical_bytes()
    if len(payload) > _MAXIMUM:
        raise StorageBackupIntegrityError("撤权账本超过受控上限")
    nonce = secrets.token_bytes(12)
    raw = _MAGIC + nonce + AESGCM(key).encrypt(nonce, payload, _MAGIC)
    temporary = parent / ("." + target.name + "." + secrets.token_hex(16) + ".partial")
    try:
        with os.fdopen(open_private_exclusive(temporary), "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if initialize:
            publish_file_no_replace(temporary, target)
        else:
            validated_regular_file(target, purpose="现有撤权账本")
            os.replace(temporary, target)
            fsync_directory(parent)
    finally:
        if temporary.exists():
            temporary.unlink()


class RevocationCheckpoint:
    """只在持有外部文件锁的上下文内添加原始已认证治理绑定。"""

    def __init__(self, path: Path, key: bytes, facts: RevocationFacts, runner: BlockingIoRunnerPort) -> None:
        self.path, self.key, self.facts, self.runner = path, key, facts, runner

    async def record(self, binding: ApplicationKnowledgeDeletionBindingV1) -> None:
        """在既有账本锁内幂等登记撤权事实，原义务冲突时拒绝覆盖。"""
        for original in self.facts.entries:
            if original.obligation_ref == binding.obligation_ref:
                if original != binding:
                    raise StorageBackupIntegrityError("撤权义务引用已绑定不同事实")
                return
        updated = RevocationFacts(
            self.facts.database_id, self.facts.storage_generation,
            self.facts.revision + 1, (*self.facts.entries, binding),
        )
        await self.runner.run(partial(write_revocation_facts, self.path, self.key, updated))
        self.facts = updated


@asynccontextmanager
async def revocation_checkpoint(
    path: Path, key_file: Path, *, database_id: str, storage_generation: str, runner: BlockingIoRunnerPort,
) -> AsyncIterator[RevocationCheckpoint]:
    """锁顺序为外部账本、投影guard、业务行；取消也关闭已经取得的文件锁。"""
    @contextmanager
    def locked() -> Iterator[RevocationCheckpoint]:
        with exclusive_tombstone_ledger_update(path) as actual:
            key = load_backup_key(key_file)
            facts = read_revocation_facts(actual, key, database_id=database_id, storage_generation=storage_generation)
            yield RevocationCheckpoint(actual, key, facts, runner)

    async with blocking_io_resource(locked(), runner) as checkpoint:
        yield checkpoint
