"""PostgreSQL 全量备份与独立候选恢复的显式资源、冻结和证据合同。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from app.infrastructure.postgres import PostgresDatabase, PostgresProfile


class PostgresBackupError(RuntimeError):
    """只携带固定错误分类，禁止输出数据库凭据、命令原始输出或业务行。"""


class PostgresBackupCleanupUnconfirmed(PostgresBackupError):
    """客户端清理未确认；工作目录所有者必须保留其挂载输入。"""


@dataclass(frozen=True, slots=True)
class BoundBackupPath:
    """明确登记需要与数据库共同冻结的文件树；角色只决定候选中的隔离相对位置。"""

    role: str
    path: Path = field(repr=False)

    def __post_init__(self) -> None:
        if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", self.role) is None or self.role == "postgres":
            raise ValueError("postgres_backup_file_role_invalid")


@dataclass(frozen=True, slots=True)
class BackupDestination:
    """私密登记的备份落点；本机维护副本与异机灾备明确区分。"""

    host_id: str
    registration_ref: str
    root: Path = field(repr=False)
    registration_file: Path = field(repr=False)
    transport: Literal["mounted_filesystem", "maintenance_local"] = "mounted_filesystem"


@dataclass(frozen=True, slots=True)
class BackupFreezeReceipt:
    """冻结上下文的实例与最新治理检查点；释放上下文之前不得恢复写入。"""

    instance_id: str
    database_id: str
    storage_generation: str
    operation_ref: str
    governance_high_water: int
    governance_sha256: str
    revocation_high_water: int
    revocation_sha256: str


@dataclass(frozen=True, slots=True)
class PostgresBackupSpec:
    """完整备份只消费显式来源、私密工作根、已登记目的和共同冻结的文件集合。"""

    source: PostgresProfile = field(repr=False)
    source_host_id: str
    backup_ref: str
    workspace_root: Path = field(repr=False)
    destination: BackupDestination
    files: tuple[BoundBackupPath, ...]
    maximum_plaintext_bytes: int
    command_timeout_seconds: int = 3600


@dataclass(frozen=True, slots=True)
class PostgresBackupArtifact:
    """已完成加密回读及pg_verifybackup的制品摘要，不声称替代真实启动恢复演练。"""

    path: Path = field(repr=False)
    backup_ref: str
    instance_id: str
    database_id: str
    storage_generation: str
    server_major: int
    system_identifier: str
    ciphertext_sha256: str
    plaintext_sha256: str
    plaintext_bytes: int
    manifest_sha256: str
    created_at_us: int


@dataclass(frozen=True, slots=True)
class PostgresRestoreSpec:
    """已完成物理验证的独立候选，供数据库身份重绑与发布使用。"""

    artifact: PostgresBackupArtifact
    target_instance_id: str
    target_root: Path = field(repr=False)


@dataclass(frozen=True, slots=True)
class PostgresRestoreReceipt:
    """记录独立候选物理准备完成；开放状态由同一最新治理锁内的发布回执证明。"""

    backup_ref: str
    target_instance_id: str
    database_id: str
    storage_generation: str
    restored_manifest_sha256: str
    state: Literal["unpublished", "ready"]
    governance_high_water: int | None = None
    revocation_high_water: int | None = None


class PostgresBackupTools(Protocol):
    """受管同版本客户端执行面；只开放两个固定工具，环境与路径都不接受自由命令。"""

    async def run(
        self,
        tool: Literal["pg_basebackup", "pg_verifybackup"],
        arguments: tuple[str, ...],
        *,
        workspace: Path,
        source: PostgresProfile | None,
        timeout_seconds: int,
    ) -> str:
        """完成或终止并回收子进程后返回有界输出，调用者只能消费固定版本等公开字段。"""
        ...


FreezeContext = Callable[[], AbstractAsyncContextManager[BackupFreezeReceipt]]
# 同一账本锁内先执行传入的纯校验，再重放治理事实并交付回执。
GovernanceContext = Callable[
    [Callable[[Mapping[str, object]], None]], AbstractAsyncContextManager[Mapping[str, object]],
]
CandidateStarter = Callable[[PostgresRestoreSpec], AbstractAsyncContextManager[PostgresDatabase]]
CandidatePublisher = Callable[[PostgresDatabase, Mapping[str, object]], Awaitable[None]]
