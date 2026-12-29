"""在实例 app_core 内追加配置修订；复用现有数据库池与事务边界。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.model_configuration import (
    MODEL_CONFIGURATION_MAX_REVISION,
    ModelRegistration,
    ReasoningMode,
    TaskModelBinding,
)
from app.application.model_configuration.service import (
    ModelConfigurationConflict,
    ModelConfigurationInvalid,
    ModelConfigurationService,
    ModelConfigurationUnavailable,
    ModelNotConfigured,
)
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresRow,
    PostgresTransaction,
    datetime_from_microseconds,
    utc_microseconds,
)
from app.schemas.model_configuration import (
    ModelConfiguration,
    ModelConfigurationRevision,
    ModelProfileSelection,
    initial_model_configuration,
)

MODEL_CONFIGURATION_DDL = (
    "CREATE TABLE app_core.model_configuration_revisions ("
    "model_ref TEXT NOT NULL CHECK(length(model_ref) BETWEEN 1 AND 128), "
    "revision BIGINT NOT NULL CHECK(revision > 0), "
    "configuration_json TEXT NOT NULL CHECK(octet_length(configuration_json) <= 16384), "
    "created_at BIGINT NOT NULL, modified_by TEXT NOT NULL CHECK(length(modified_by) BETWEEN 1 AND 256), "
    "PRIMARY KEY(model_ref,revision))",
    "CREATE TABLE app_core.model_selection (singleton BOOLEAN PRIMARY KEY CHECK(singleton), "
    "model_ref TEXT NOT NULL CHECK(length(model_ref) BETWEEN 1 AND 128))",
)


async def prepare_registered_models(tx: PostgresTransaction, models: tuple[ModelRegistration, ...]) -> None:
    """显式准备登记的模型，首次登记顺序决定初始选择；再次准备保留选择和全部修订。"""
    if not models:
        return
    now = utc_microseconds(datetime.now(UTC))
    for ref, context_length, capabilities in sorted(models, key=lambda item: item[0]):
        if (context_length is None) != (capabilities is None):
            raise ValueError("模型登记缺少配套生成能力或服务窗口")
        if context_length is not None and capabilities is not None:
            initial = initial_model_configuration(context_length, capabilities).model_dump_json()
            await tx.execute("INSERT INTO app_core.model_configuration_revisions "
                             "VALUES (%s,1,%s,%s,'installation') ON CONFLICT DO NOTHING", (ref, initial, now))
    await tx.execute("INSERT INTO app_core.model_selection VALUES (TRUE,%s) ON CONFLICT DO NOTHING", (models[0][0],))


async def read_active_model(tx: PostgresTransaction, *, lock: bool = False) -> str | None:
    """受理事务对默认选择加共享锁，让显式切换与任务提交存在确定顺序。"""
    row = await tx.fetch_one("SELECT model_ref FROM app_core.model_selection WHERE singleton" +
                             (" FOR SHARE" if lock else ""))
    if row is None:
        return None
    ref = row["model_ref"]
    if not isinstance(ref, str) or not ref:
        raise ModelConfigurationUnavailable("默认模型引用无效")
    return ref


async def read_model_revision(tx: PostgresTransaction, model_ref: str) -> ModelConfigurationRevision:
    """按模型和倒序修订走复合主键，只读一条完整配置。"""
    return _revision(await tx.fetch_one("SELECT * FROM app_core.model_configuration_revisions "
                                        "WHERE model_ref=%s ORDER BY revision DESC LIMIT 1", (model_ref,)))


def _revision(row: PostgresRow | None) -> ModelConfigurationRevision:
    """记录缺失或格式损坏不能用进程默认值替代。"""
    if row is None:
        raise ModelConfigurationUnavailable("模型尚无配置修订，请检查该实例的模型准备结果")
    try:
        return ModelConfigurationRevision(model_ref=row["model_ref"], revision=row["revision"],
            configuration=ModelConfiguration.model_validate(loads_strict_json(row["configuration_json"])),
            created_at=datetime_from_microseconds(row["created_at"]), modified_by=row["modified_by"])
    except (ValueError, TypeError, OverflowError):
        raise ModelConfigurationUnavailable("模型配置无法读取，请检查实例配置完整性") from None


async def resolve_admission(tx: PostgresTransaction, service: ModelConfigurationService,
                            selection: ModelProfileSelection | None = None, *,
                            preferred: ReasoningMode | None = None) -> TaskModelBinding:
    """在调用方受理事务提交前同时固定默认选择和该模型的参数修订。"""
    ref = await read_active_model(tx, lock=True)
    if ref is None:
        raise ModelNotConfigured("实例尚未准备新任务默认模型")
    from runtime_control.model_switch import admission_lock_key, scope_is_open
    scope = "chat:" + ref
    gate = await tx.fetch_one("SELECT pg_try_advisory_xact_lock_shared(%s) AS allowed", (admission_lock_key(scope),))
    if not gate or not gate["allowed"] or not scope_is_open(service.plugin_file, scope):
        raise ModelConfigurationUnavailable("此模型正在切换，新任务暂缓受理")
    await tx.lock("model_configuration", ref, shared=True)
    return await service.resolve_for(ref, lambda key: read_model_revision(tx, key), selection, preferred=preferred)


class PostgresModelConfigurationStore:
    """只拥有配置 SQL，不拥有数据库连接生命周期。"""

    def __init__(self, database: PostgresDatabase) -> None:
        """绑定当前实例已经受管的 app_core 数据库。"""
        self.database = database

    @asynccontextmanager
    async def admission(self, service: ModelConfigurationService) -> AsyncIterator[TaskModelBinding]:
        """跨库评测受理在其业务事务提交后释放同一组选择锁。"""
        async with self.database.transaction() as tx:
            yield await resolve_admission(tx, service)

    async def prepare(self, models: tuple[ModelRegistration, ...]) -> None:
        """显式为新增登记项准备初始参数。"""
        async with self.database.transaction() as tx:
            await prepare_registered_models(tx, models)

    async def active(self) -> str | None:
        """读取实例当前的新任务默认模型。"""
        async with self.database.transaction(read_only=True) as tx:
            return await read_active_model(tx)

    async def activate(self, model_ref: str, expected: str) -> None:
        """同一实例的切换使用行锁和预期选择，绝不复制模型参数。"""
        async with self.database.transaction() as tx:
            row = await tx.fetch_one("UPDATE app_core.model_selection SET model_ref=%s "
                                     "WHERE singleton AND model_ref=%s RETURNING model_ref", (model_ref, expected))
            if row is None and await read_active_model(tx, lock=True) != model_ref:
                raise ModelConfigurationConflict("默认模型已变化，请刷新列表")

    async def latest(self, model_ref: str) -> ModelConfigurationRevision:
        """只读取指定模型的当前修订。"""
        async with self.database.transaction(read_only=True) as tx:
            return await read_model_revision(tx, model_ref)

    async def get(self, model_ref: str, revision: int) -> ModelConfigurationRevision:
        """读取同一模型的历史目标。"""
        async with self.database.transaction(read_only=True) as tx:
            row = await tx.fetch_one("SELECT * FROM app_core.model_configuration_revisions "
                                     "WHERE model_ref=%s AND revision=%s", (model_ref, revision))
        if row is None:
            raise ModelConfigurationInvalid("目标模型配置修订不存在")
        return _revision(row)

    async def history(self, model_ref: str, *, before: int | None = None,
                      limit: int = 20) -> tuple[ModelConfigurationRevision, ...]:
        """单模型游标分页。"""
        if (not 1 <= limit <= 100 or before is not None
                and (type(before) is not int or not 1 <= before <= MODEL_CONFIGURATION_MAX_REVISION)):
            raise ValueError("模型配置历史分页无效")
        async with self.database.transaction(read_only=True) as tx:
            rows = await tx.fetch_all("SELECT * FROM app_core.model_configuration_revisions WHERE model_ref=%s "
                "AND (%s::bigint IS NULL OR revision < %s) ORDER BY revision DESC LIMIT %s",
                (model_ref, before, before, limit))
        return tuple(_revision(row) for row in rows)

    async def append(self, model_ref: str, configuration: ModelConfiguration, *, expected_revision: int,
                     modified_by: str) -> ModelConfigurationRevision:
        """只串行化同一模型的修改，受理读取持共享锁直到任务提交。"""
        proposed = ModelConfigurationRevision(model_ref=model_ref, revision=expected_revision + 1,
            configuration=configuration, created_at=datetime.now(UTC), modified_by=modified_by)
        async with self.database.transaction() as tx:
            await tx.lock("model_configuration", model_ref)
            current = await read_model_revision(tx, model_ref)
            if current.revision != expected_revision:
                raise ModelConfigurationConflict("模型配置已更新，请重新读取后保存")
            await tx.execute("INSERT INTO app_core.model_configuration_revisions "
                "VALUES (%s,%s,%s,%s,%s)", (model_ref, proposed.revision, configuration.model_dump_json(),
                                             utc_microseconds(proposed.created_at), modified_by))
        return proposed
