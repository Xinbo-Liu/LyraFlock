"""声明应用 PostgreSQL 的固定预算、实例绑定和脱敏故障类型。"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from agent_contracts.deployment.postgres_roles import ApplicationPostgresDomain
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError

PostgresDomain = ApplicationPostgresDomain
POOL_LIMITS = {"app_core": 8, "wb_identity": 2, "wb_upload": 2, "wb_ocr": 2, "app_ops": 1}
POSTGRES_CONNECT_TIMEOUT_SECONDS = 3
POSTGRES_POOL_TIMEOUT_SECONDS = 1.0
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class PostgresError(RuntimeError):
    """只携带固定故障分类，不携带 SQL、参数、凭据或数据库详情。"""

    def __init__(self, code: str, *, sqlstate: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.sqlstate = sqlstate


class PostgresIntegrityError(PostgresError):
    """唯一键、引用或检查约束拒绝当前事务。"""


class PostgresUnavailableError(PostgresError, StorageUnavailableError):
    """连接、等待或事务预算不足；调用者不得据此重放外部副作用。"""


class PostgresCommitOutcomeUnknown(PostgresError, StorageCommitOutcomeUnknown):
    """提交阶段连接丢失或取消，必须按业务幂等键独立回读确定结果。"""


@dataclass(frozen=True, slots=True)
class PostgresProfile:
    """把一个职责连接池绑定到唯一实例、数据库身份、代次和认证角色。"""

    instance_id: str
    database_id: str
    storage_generation: str
    domain: PostgresDomain
    host: str
    hostaddr: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)
    sslmode: Literal["disable", "verify-full"] = "verify-full"
    sslrootcert: str = ""
    purpose: Literal["runtime", "read_only", "migration", "maintenance", "backup"] = "runtime"
    max_size: int | None = None

    def __post_init__(self) -> None:
        """拒绝不完整的绑定和超出职责预算的连接数。"""
        if self.domain not in POOL_LIMITS or self.purpose not in {
            "runtime", "read_only", "migration", "maintenance", "backup",
        }:
            raise ValueError("PostgreSQL 职责非法")
        for value in (self.instance_id, self.database_id, self.storage_generation):
            if not _REFERENCE.fullmatch(value):
                raise ValueError("PostgreSQL 实例身份非法")
        for value in (self.dbname, self.user):
            if not _IDENTIFIER.fullmatch(value):
                raise ValueError("PostgreSQL 数据库或角色非法")
        if not isinstance(self.hostaddr, str):
            raise ValueError("PostgreSQL 地址绑定必须为文本")
        ipaddress.ip_address(self.hostaddr)
        if (
            not isinstance(self.host, str)
            or not self.host
            or any(char.isspace() or char in "=/\\" for char in self.host)
        ):
            raise ValueError("PostgreSQL 主机绑定非法")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("PostgreSQL 端口非法")
        if not isinstance(self.password, str) or not self.password or "\x00" in self.password:
            raise ValueError("PostgreSQL 必须使用显式密码 Secret")
        if self.sslmode not in {"disable", "verify-full"}:
            raise ValueError("PostgreSQL 传输模式非法")
        if not isinstance(self.sslrootcert, str):
            raise ValueError("PostgreSQL TLS 根证书路径必须为文本")
        if self.sslmode == "verify-full" and not self.sslrootcert:
            raise ValueError("PostgreSQL TLS 必须绑定根证书")
        limit = POOL_LIMITS[self.domain]
        if self.max_size is None:
            object.__setattr__(self, "max_size", limit)
        elif type(self.max_size) is not int or not 1 <= self.max_size <= limit:
            raise ValueError("PostgreSQL 连接池超过职责预算")


def utc_microseconds(value: datetime) -> int:
    """把带时区时间无损转换为 UTC 整数微秒，避免浮点时间戳舍入。"""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("PostgreSQL 时间必须带时区")
    delta = value.astimezone(UTC) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def datetime_from_microseconds(value: int) -> datetime:
    """从数据库整数微秒恢复带 UTC 时区的业务时间。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("PostgreSQL 时间必须是整数微秒")
    return _EPOCH + timedelta(microseconds=value)
