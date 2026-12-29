"""通过独立内部入口安装或核对当前数据库目录，应用启动不得调用。"""

from __future__ import annotations

from knowledge_base.domain.governance.control import DatabaseMigrationBindingV1, DatabaseMigrationResultV1
from knowledge_base.ports.control import DatabaseMigrationPort


class KnowledgeDatabaseMigrationService:
    """使用专用凭据端口安装或核对当前目录，并发布当前说明；普通启动不承担此职责。"""

    def __init__(self, migration: DatabaseMigrationPort, *, binding: DatabaseMigrationBindingV1) -> None:
        """绑定独立目录维护端口和当前发布锁定的数据库身份。

        参数:
            migration（DatabaseMigrationPort）表示持有 migrator 专用凭据，安装或核对当前目录的端口。
            binding（DatabaseMigrationBindingV1）表示当前发布锁定的完整数据库对象身份。
        """

        if not isinstance(binding, DatabaseMigrationBindingV1):
            raise TypeError("数据库迁移服务必须接收冻结迁移绑定")
        self._migration = migration
        self._binding = binding

    async def migrate(self) -> DatabaseMigrationResultV1:
        """委托端口安装或核对当前目录，并检查返回的完整身份。

        返回:
            DatabaseMigrationResultV1: 与注入绑定一致的结构结果及独立说明同步结果。
        """

        result = await self._migration.migrate_database(self._binding)
        if not isinstance(result, DatabaseMigrationResultV1):
            raise RuntimeError("数据库迁移端口返回了非冻结结果")
        if result.binding != self._binding:
            raise RuntimeError("数据库迁移端口返回的冻结绑定与调用不一致")
        return result
