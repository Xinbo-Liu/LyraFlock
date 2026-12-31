"""实例插件非敏感策略的 PostgreSQL 修订存储，部署配置仍由宿主独立管理。"""

from datetime import UTC, datetime

from agent_contracts.foundation.strict_json import loads_strict_json
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationNotFound,
    PluginConfigurationUnavailable,
)
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, datetime_from_microseconds, utc_microseconds
from app.schemas.plugin_configuration import PluginConfiguration, PluginConfigurationRevision
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration

PLUGIN_CONFIGURATION_DDL = (
    "CREATE TABLE app_core.plugin_configuration_revisions ("
    "plugin_id TEXT NOT NULL CHECK(length(plugin_id) BETWEEN 1 AND 128), "
    "revision BIGINT NOT NULL CHECK(revision > 0), "
    "configuration_json TEXT NOT NULL CHECK(octet_length(configuration_json) <= 65536), "
    "created_at BIGINT NOT NULL, modified_by TEXT NOT NULL CHECK(length(modified_by) BETWEEN 1 AND 256), "
    "PRIMARY KEY(plugin_id,revision))",
    "INSERT INTO app_core.plugin_configuration_revisions VALUES ('"
    + TIME_CALIBRATION_PLUGIN_ID
    + "',1,'"
    + TimeCalibrationConfiguration().model_dump_json().replace("'", "''")
    + "',(extract(epoch FROM clock_timestamp()) * 1000000)::bigint,'installation')",
)


def _revision(row: PostgresRow | None) -> PluginConfigurationRevision:
    """缺失及损坏必须报告，不回填默认值或泄露原始配置。"""
    if row is None:
        raise PluginConfigurationNotFound("插件配置不存在，请检查实例初始化或升级结果")
    try:
        configuration = loads_strict_json(row["configuration_json"])
        revision = PluginConfigurationRevision.model_validate(
            {
                "plugin_id": row["plugin_id"],
                "revision": row["revision"],
                "configuration": configuration,
                "created_at": datetime_from_microseconds(row["created_at"]),
                "modified_by": row["modified_by"],
            }
        )
        if revision.configuration.model_dump(mode="json") != configuration:
            raise ValueError("plugin_policy_snapshot_incomplete")
        return revision
    except (ValueError, TypeError, OverflowError):
        raise PluginConfigurationUnavailable("插件配置无法读取，请检查实例配置完整性") from None


class PostgresPluginPolicyStore:
    """复用实例数据库；低频配置写入以事务锁保护修订比较。"""

    def __init__(self, database: PostgresDatabase) -> None:
        """使用宿主已经拥有的数据库连接池。"""
        self.database = database

    async def latest(self, plugin_id: str) -> PluginConfigurationRevision:
        """按插件主键倒序读取，不扫描其他插件历史。"""
        async with self.database.transaction(read_only=True) as tx:
            return _revision(
                await tx.fetch_one(
                    "SELECT * FROM app_core.plugin_configuration_revisions "
                    "WHERE plugin_id=%s ORDER BY revision DESC LIMIT 1",
                    (plugin_id,),
                )
            )

    async def mcp_instances(self) -> tuple[PluginConfigurationRevision, ...]:
        """先取各实例最新修订，再筛选 MCP 策略，避免恢复已替换的旧配置。"""
        async with self.database.transaction(read_only=True) as tx:
            rows = await tx.fetch_all(
                "SELECT * FROM (SELECT DISTINCT ON (plugin_id) * FROM app_core.plugin_configuration_revisions "
                "ORDER BY plugin_id,revision DESC) p WHERE configuration_json::json->>'kind'='mcp'")
            return tuple(_revision(row) for row in rows)

    async def revisions(self, plugin_id: str) -> tuple[PluginConfigurationRevision, ...]:
        """按修订号降序返回指定实例的历史，供运行状态对账。"""
        async with self.database.transaction(read_only=True) as tx:
            rows = await tx.fetch_all("SELECT * FROM app_core.plugin_configuration_revisions WHERE plugin_id=%s "
                                      "ORDER BY revision DESC", (plugin_id,))
            return tuple(_revision(row) for row in rows)

    async def import_revision(self, modified_by: str) -> PluginConfigurationRevision | None:
        """用导入操作的主体标记查回原修订，不以实例当前版本代替。"""
        async with self.database.transaction(read_only=True) as tx:
            row = await tx.fetch_one("SELECT * FROM app_core.plugin_configuration_revisions WHERE modified_by=%s",
                                     (modified_by,))
            return _revision(row) if row else None

    async def append(
        self, plugin_id: str, configuration: PluginConfiguration, *, expected_revision: int, modified_by: str
    ) -> PluginConfigurationRevision:
        """比较与追加在同一事务完成；调用失败不产生部分策略。"""
        proposed = PluginConfigurationRevision(
            plugin_id=plugin_id,
            revision=expected_revision + 1,
            configuration=configuration,
            created_at=datetime.now(UTC),
            modified_by=modified_by,
        )
        async with self.database.transaction() as tx:
            if plugin_id == "lyra_web":
                # 修改激活修订与任务派发、采用互斥，避免读到旧配置后仍能提交。
                await tx.lock("plugin-configuration", plugin_id)
            await tx.execute("LOCK TABLE app_core.plugin_configuration_revisions IN SHARE ROW EXCLUSIVE MODE")
            row = await tx.fetch_one(
                "SELECT * FROM app_core.plugin_configuration_revisions "
                "WHERE plugin_id=%s ORDER BY revision DESC LIMIT 1",
                (plugin_id,),
            )
            if row is None and expected_revision != 0:
                raise PluginConfigurationNotFound("插件配置不存在，请检查实例初始化或升级结果")
            if (0 if row is None else _revision(row).revision) != expected_revision:
                raise PluginConfigurationConflict("插件配置已更新，请重新读取后保存")
            await tx.execute(
                "INSERT INTO app_core.plugin_configuration_revisions "
                "(plugin_id,revision,configuration_json,created_at,modified_by) VALUES (%s,%s,%s,%s,%s)",
                (
                    plugin_id,
                    proposed.revision,
                    configuration.model_dump_json(),
                    utc_microseconds(proposed.created_at),
                    modified_by,
                ),
            )
        return proposed
