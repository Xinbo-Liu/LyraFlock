"""从固定私密文件加载应用数据库配置，不读取 libpq 环境变量或隐式服务。"""

from __future__ import annotations

from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from app.filesystem.private_files import read_private_bytes
from app.infrastructure.postgres.contracts import PostgresProfile


def load_postgres_profile(path: Path) -> PostgresProfile:
    """加载精确字段的 Secret，错误不得暴露配置原文。"""
    return parse_postgres_profile(read_private_bytes(path, purpose="应用 PostgreSQL Secret"))


def parse_postgres_profile(raw: bytes) -> PostgresProfile:
    """解释已完成文件身份校验的私密字节；宿主安装预检与运行时使用同一结构真源。"""
    try:
        value = loads_strict_json(raw.decode("utf-8"))
        if not isinstance(value, dict) or value.pop("format", None) != "lyraflock-application-postgres-v1":
            raise ValueError("未知格式")
        return PostgresProfile(**value)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("应用 PostgreSQL Secret 结构或绑定非法") from None
