"""声明 PostgreSQL 固定连接身份、凭据角色与脱敏异常；不持有驱动、Socket 或 Secret 文件能力。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final


@dataclass(frozen=True, slots=True)
class PostgresConnectionPolicyV1:
    """固定数据库、协议和会话身份；调用方只能选择凭据角色，不能覆盖这些字段。"""

    database_name: str
    database_host: str
    database_port: int
    connect_timeout_seconds: int
    transport_sslmode: str
    server_major_version: int
    application_name: str
    session_options: str

    def supports_server_version(self, version: object) -> bool:
        """按系统目录所需的主版本判断可用性，部署镜像身份由安装器核验。"""
        return type(version) is int and version // 10_000 == self.server_major_version


POSTGRES_CONNECTION_POLICY_V1: Final[PostgresConnectionPolicyV1] = PostgresConnectionPolicyV1(
    database_name="knowledge_base",
    database_host="kb-postgres",
    database_port=5432,
    connect_timeout_seconds=5,
    transport_sslmode="disable",
    server_major_version=18,
    application_name="lyraflock-kb-schema-1",
    session_options="-csearch_path= -cTimeZone=UTC -cDateStyle=ISO,YMD",
)


class PostgresCredentialProfileV1(StrEnum):
    """固定 PostgreSQL 文件 Secret 消费者；枚举值不等于路径或角色。"""

    CONTROL_SERVICE = "control_service"
    QUERY_READER = "query_reader"
    IMPORT_BUILD_SERVICE = "import_build_service"
    MIGRATOR = "migrator"


class PostgresCredentialError(RuntimeError):
    """固定 PostgreSQL 文件 Secret 不可安全读取或不符合冻结格式。"""


class PostgresConnectionError(RuntimeError):
    """受控 PostgreSQL 连接无法建立或服务端身份不匹配。"""

    def __init__(self, message: str = "", *, retryable: bool = False) -> None:
        """只有驱动明确报告的暂时连接故障可重试；身份或配置不符默认立即停止。"""
        super().__init__(message)
        self.retryable = retryable


class PostgresStatementRejectedError(RuntimeError):
    """数据库仅以冻结 allowlist 机器码拒绝固定语句。"""

    def __init__(self, failure_code: str) -> None:
        """保存数据库固定语句返回的受控拒绝码。

        参数:
            failure_code（str）表示 allowlist 内可向应用层暴露的语句拒绝分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


class PostgresStatementExecutionError(RuntimeError):
    """数据库已返回语句或事务错误；只保留 SQLSTATE，不复制供应商正文。"""

    def __init__(self, sqlstate: str | None) -> None:
        """记录受限的协议错误类别，使诊断与连接故障区分。"""

        super().__init__("postgres_statement_failed")
        self.sqlstate = sqlstate if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate) else None

    @property
    def retryable(self) -> bool:
        """固定事务冲突、短时超限及连接中断可重新读取，协议或完整性错误不能重试。"""
        return self.sqlstate in {"40001", "40P01", "57014"} or (
            (self.sqlstate or "").startswith("08") and self.sqlstate != "08P01"
        )


__all__ = [
    "POSTGRES_CONNECTION_POLICY_V1",
    "PostgresConnectionError",
    "PostgresConnectionPolicyV1",
    "PostgresCredentialError",
    "PostgresCredentialProfileV1",
    "PostgresStatementExecutionError",
    "PostgresStatementRejectedError",
]
