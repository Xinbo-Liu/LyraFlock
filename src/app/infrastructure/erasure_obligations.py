"""在线逻辑擦除的持久义务；物理证明只能由独立维护身份推进。"""

from datetime import datetime
from hashlib import sha256

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds

POSTGRES_ERASURE_DDL = (
    (
        "CREATE TABLE app_core.physical_erasure_obligations (\n        operation_ref "
        'TEXT COLLATE "C" PRIMARY KEY,\n        scope_json TEXT COLLATE "C" NOT NULL CHECK(scope_json IS '
        "JSON),\n        created_at_us BIGINT NOT NULL,\n        cleanup_revision "
        'BIGINT NOT NULL CHECK(cleanup_revision>=1),\n        state TEXT COLLATE "C" NOT NULL '
        "DEFAULT 'pending' CHECK(state IN ('pending','rewritten','wal_retired'))\n    "
        ")"
    ),
    (
        "CREATE INDEX core_erasure_pending ON "
        "app_core.physical_erasure_obligations(state,created_at_us,operation_ref)"
    ),
)


async def record_erasure_obligation(
    connection: PostgresTransaction, *, operation_ref: str, scope: tuple[str, str, str, int], observed_at: datetime
) -> None:
    """同一业务事务登记最高修订；重复调用不能把已经完成的不同范围混为一条义务。"""
    await _record(
        connection,
        operation_ref=operation_ref,
        scope={
            "kind": "knowledge",
            "space_ref": scope[0],
            "object_kind": scope[1],
            "object_ref": scope[2],
            "effect_revision": scope[3],
        },
        revision=scope[3],
        observed_at=observed_at,
    )


async def record_conversation_erasure(
    connection: PostgresTransaction,
    *,
    owner: str,
    conversation_id: str,
    deleted_at_us: int,
    observed_at: datetime,
) -> None:
    """同一删除生命周期得到稳定义务引用，永久删除和到期维护共用。"""
    scope: dict[str, JsonValue] = {
        "kind": "conversation",
        "authorization_space_ref": owner,
        "conversation_id": conversation_id,
        "deleted_at_us": deleted_at_us,
    }
    reference = "erase_" + sha256(canonical_json_bytes(scope)).hexdigest()
    await _record(connection, operation_ref=reference, scope=scope, revision=1, observed_at=observed_at)


async def record_task_erasure(
    connection: PostgresTransaction,
    *,
    task_ref: str,
    owner_source: str,
    owner_namespace: str,
    principal_id: str,
    created_at_us: int,
    revision: int,
    observed_at: datetime,
) -> None:
    """独立任务删除也保留物理处理义务，任务原始创建时刻阻止引用复用混淆。"""
    scope: dict[str, JsonValue] = {
        "kind": "task",
        "task_ref": task_ref,
        "owner_source": owner_source,
        "owner_namespace": owner_namespace,
        "principal_id": principal_id,
        "created_at_us": created_at_us,
    }
    reference = "erase_" + sha256(canonical_json_bytes(scope)).hexdigest()
    await _record(connection, operation_ref=reference, scope=scope, revision=revision, observed_at=observed_at)


async def _record(
    connection: PostgresTransaction,
    *,
    operation_ref: str,
    scope: dict[str, JsonValue],
    revision: int,
    observed_at: datetime,
) -> None:
    """只插入和核对义务；状态推进由独立维护角色执行，不需要运行角色的 UPDATE 权限。"""
    raw = dumps_canonical_json(scope)
    await connection.execute(
        (
            "INSERT INTO physical_erasure_obligations(operation_ref,scope_json,created_at"
            "_us,cleanup_revision) VALUES (%s,%s,%s,%s) ON CONFLICT(operation_ref) DO "
            "NOTHING"
        ),
        (operation_ref, raw, utc_microseconds(observed_at), revision),
    )
    row = await connection.fetch_one(
        "SELECT scope_json,cleanup_revision FROM physical_erasure_obligations WHERE operation_ref=%s",
        (operation_ref,),
    )
    if row is None or row["scope_json"] != raw or row["cleanup_revision"] != revision:
        raise ValueError("物理擦除义务范围与原治理操作不一致")
