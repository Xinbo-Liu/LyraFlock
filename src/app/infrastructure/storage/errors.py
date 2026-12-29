"""存储备份、验证、恢复与受管制品治理共用的稳定异常类型。"""

from __future__ import annotations


class StorageBackupError(RuntimeError):
    """表示备份、验证或恢复未能安全完成。"""


class StorageBackupConfigurationError(StorageBackupError):
    """表示路径、密钥或调用参数不满足安全约束。"""


class StorageBackupIntegrityError(StorageBackupError):
    """表示 PostgreSQL、备份格式、摘要或 GCM 认证校验失败。"""
