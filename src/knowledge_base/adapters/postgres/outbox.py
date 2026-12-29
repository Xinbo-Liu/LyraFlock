"""一次性任务只经 PostgreSQL 受控函数领取、扫描和完成。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.governance.application_interruption import verify_one_shot_terminal_task_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresTransactionConnectionPort
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.control import require_caller_uid_v1
from knowledge_base.domain.governance.deletion_claim import DELETION_CLAIM_TASK_TYPES_V1, DeletionClaimInspectionV1
from knowledge_base.domain.governance.outbox import (
    DueScanTypeV1,
    KnowledgeOutboxContractError,
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.outbox import OutboxClaimTransactionPort


class PostgresOutboxAdapterError(RuntimeError):
    """数据库任务的固定字段缺失、与登记值不一致或违反固定领取动作。"""


class PostgresOutboxTaskRepository:
    """通过控制角色受控函数管理任务及 CAS 恢复，不直接访问权威关系表。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None) -> None:
        """绑定容器组合根已经核验的部署端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示本次 launcher 密封的固定服务端点；直接生产调用可省略。
        """
        self._endpoints = endpoints

    async def read_abandoned_cas_publications(
        self, *, after_ref: str | None = None
    ) -> tuple[CasProducerIdentityV1, ...]:
        """只读原 PG 放弃事实与不可变生产者快照，未知状态继续保留。"""
        rows = await self._cas_rows(
            "SELECT value FROM kb_control.read_abandoned_cas_publications_v1(%s::uuid) AS value",
            (after_ref,),
            readonly=True,
        )
        return tuple(CasProducerIdentityV1.from_object(row[0]) for row in rows)

    async def prepare_cas_reclaim(self, producer: CasProducerIdentityV1, *, absence_digest: str) -> None:
        """短事务重核原状态；相关引用待清退时延后准备，保留的共享引用不派发物理删除。"""
        if absence_digest != producer.absence_digest:
            raise PostgresOutboxAdapterError("cas_producer_absence_identity_mismatch")
        await self._cas_rows(
            "SELECT kb_control.prepare_cas_publication_reclaim_v1(%s::uuid,%s::jsonb,%s::bytea)",
            (
                producer.publication_ref,
                canonical_json_bytes_v1(producer.to_object()).decode("utf-8"),
                bytes.fromhex(absence_digest.removeprefix("sha256:")),
            ),
            readonly=False,
        )

    async def read_terminal_cas_deletions(self, *, after_ref: str | None = None) -> tuple[OutboxTaskV1, ...]:
        """槽位是恢复唯一入口；宿主已清理后的冷重启仍能继续原 token。"""
        rows = await self._cas_rows(
            "SELECT outbox_ref,space_ref,operation_ref,task_type,payload,payload_canonical_bytes,payload_digest,"
            "state,attempt_count,next_attempt_at,external_result_digest,created_at,completed_at "
            "FROM kb_control.read_terminal_cas_deletions_v1(%s::uuid)",
            (after_ref,),
            readonly=True,
        )
        tasks: list[OutboxTaskV1] = []
        for row in rows:
            task = _task_from_row(row)
            if task is None:
                raise PostgresOutboxAdapterError("cas_terminal_task_missing")
            CasReclaimTerminalInspectionV1.from_task(task)
            tasks.append(task)
        return tuple(tasks)

    async def close_cas_deletion(self, inspection: CasReclaimTerminalInspectionV1) -> None:
        """只核已证明缺席的原执行者身份；连接/回执未知时保留同一 token 继续读取。"""
        await self._cas_rows(
            "SELECT kb_control.close_cas_deletion_slot_v1(%s::uuid,%s::uuid,%s,%s,%s::bytea,%s::bytea)",
            (
                inspection.outbox_ref,
                inspection.slot.token,
                inspection.slot.generation,
                inspection.attempt_count,
                bytes.fromhex(inspection.payload_digest[7:]),
                bytes.fromhex(inspection.result_digest[7:]),
            ),
            readonly=False,
        )

    async def _cas_rows(
        self, statement: str, parameters: Sequence[object], *, readonly: bool
    ) -> Sequence[Sequence[object]]:
        """复用控制角色短事务，读写明确区分且不开放直接表访问。"""
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE,
                endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            if readonly:
                await cursor.execute("SET TRANSACTION READ ONLY")
            await cursor.execute(statement, parameters)
            rows: list[Sequence[object]] = []
            while (row := await cursor.fetchone()) is not None:
                rows.append(row)
            return tuple(rows)

    async def requires_access_change_publication(self) -> bool:
        """读取不可撤销的备份历史和既有发布任务；不以本机配置是否存在决定保护范围。"""
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints,
            ) as connection,
            connection.transaction(), connection.cursor() as cursor,
        ):
            await cursor.execute("SET TRANSACTION READ ONLY")
            await cursor.execute("SELECT kb_control.access_change_publication_required_v1()")
            row = await cursor.fetchone()
            if row is None or len(row) != 1 or type(row[0]) is not bool:
                raise PostgresOutboxAdapterError("access_change_publication_state_invalid")
            return row[0]

    async def scan_due(
        self,
        scan_type: DueScanTypeV1,
        *,
        caller_uid: int,
    ) -> OutboxTaskV1 | None:
        """以固定维护 UID 执行服务器到期扫描；数据库可创建任务或更新扫描上下文。

        参数:
            scan_type（DueScanTypeV1）表示冻结合同允许检查的待办任务类型。
            caller_uid（int）表示 Linux 启动器认证后的本机维护账户 UID。

        返回:
            OutboxTaskV1 | None: 服务器选择或生成的一项任务；没有候选时为空，不代表已执行外部工作。
        """

        if not isinstance(scan_type, DueScanTypeV1):
            raise PostgresOutboxAdapterError("outbox_scan_type_invalid")
        trusted_uid = require_caller_uid_v1(caller_uid)
        return await self._claim(
            action=OutboxClaimActionV1.SCAN_DUE,
            task_type=scan_type.value,
            caller_uid=trusted_uid,
        )

    async def read_terminal(self, original: OneShotTaskInputV1) -> OutboxTaskV1 | None:
        """用控制角色独立只读原终态，原 attempt 改变或 payload 不符不能授权旧清理。

        参数:
            original（OneShotTaskInputV1）表示宿主核验的原输入，不包含数据库凭据。

        返回:
            OutboxTaskV1 | None: 同输入且允许清理的确定终态；尚未终结时为空。
        """
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints,
            ) as connection,
            connection.transaction(), connection.cursor() as cursor,
        ):
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            await cursor.execute(
                "SELECT outbox_ref,space_ref,operation_ref,task_type,payload,payload_canonical_bytes,payload_digest,"
                "state,attempt_count,next_attempt_at,external_result_digest,created_at,completed_at "
                "FROM kb_control.read_one_shot_terminal_task_v1(%s::uuid,%s)",
                (original.outbox_ref, original.attempt_count),
            )
            task = _task_from_row(await cursor.fetchone())
            if await cursor.fetchone() is not None:
                raise PostgresOutboxAdapterError("one_shot_terminal_task_not_unique")
            if task is not None:
                verify_one_shot_terminal_task_v1(task, original)
            return task

    async def claim_next(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        action: OutboxClaimActionV1,
    ) -> OutboxTaskV1 | None:
        """普通领取只允许 pending 或到期 retry，对账必须走同事务端口。

        参数:
            task_type（OutboxTaskTypeV1）表示需要领取的冻结待办任务类型。
            action（OutboxClaimActionV1）表示必须为普通 ``CLAIM_NEXT`` 的数据库动作。

        返回:
            OutboxTaskV1 | None: 已原子转为运行态的下一项任务；当前没有可领取任务时为空。
        """

        if not isinstance(task_type, OutboxTaskTypeV1):
            raise PostgresOutboxAdapterError("outbox_task_type_invalid")
        if action is not OutboxClaimActionV1.CLAIM_NEXT:
            raise PostgresOutboxAdapterError("outbox_claim_action_invalid")
        return await self._claim(action=action, task_type=task_type.value, caller_uid=None)

    @asynccontextmanager
    async def normal_claim_transaction(self, task_type: OutboxTaskTypeV1) -> AsyncIterator[OutboxClaimTransactionPort]:
        """持有删除义务及空间行锁，宿主只读检查后才执行 claim_inspected。

        参数:
            task_type（OutboxTaskTypeV1）表示固定删除或 Qdrant 控制任务类型。

        产出:
            OutboxClaimTransactionPort: 绑定同一数据库连接的普通领取事务。
        """
        if task_type not in DELETION_CLAIM_TASK_TYPES_V1:
            raise PostgresOutboxAdapterError("deletion_claim_task_type_invalid")
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
        ):
            yield _PostgresClaimTransaction(connection, task_type, reconcile_only=False)

    @asynccontextmanager
    async def reconcile_transaction(
        self,
        task_type: OutboxTaskTypeV1,
    ) -> AsyncIterator[OutboxClaimTransactionPort]:
        """以同一连接和行锁检查待领取任务，并按精确身份完成对账领取。

        参数:
            task_type（OutboxTaskTypeV1）表示本事务唯一允许检查和领取的待办任务类型。

        产出:
            OutboxClaimTransactionPort: 仅产生一个绑定当前数据库事务和行锁的对账端口。
        """

        if not isinstance(task_type, OutboxTaskTypeV1):
            raise PostgresOutboxAdapterError("outbox_task_type_invalid")
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE,
                endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
        ):
            yield _PostgresClaimTransaction(connection, task_type)

    async def complete(
        self,
        task: OutboxTaskV1,
        completion: OutboxTaskCompletionV1,
    ) -> OutboxTaskV1:
        """在同一事务内提交独立重建结果并核对返回身份；重试时间只能由数据库计算。

        参数:
            task（OutboxTaskV1）表示当前连接外已经领取并完成独立处理的运行任务。
            completion（OutboxTaskCompletionV1）表示待由数据库采纳的确定终态、重试或结果未知建议。

        返回:
            OutboxTaskV1: 数据库完成函数返回且身份、载荷和本次完成建议均一致的最新任务行。
        """

        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE,
                endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
        ):
            return await _complete_on_connection(connection, task, completion)

    async def _claim(
        self,
        *,
        action: OutboxClaimActionV1,
        task_type: str,
        caller_uid: int | None,
    ) -> OutboxTaskV1 | None:
        """在单个提交事务中调用固定三参数领取函数。"""

        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE,
                endpoints=self._endpoints,
            ) as connection,
            connection.transaction(),
        ):
            if action is OutboxClaimActionV1.SCAN_DUE and task_type == DueScanTypeV1.BACKUP_VERIFY.value:
                async with connection.cursor() as cursor:
                    await cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            task = await _claim_one(
                connection,
                action=action,
                task_type=task_type,
                caller_uid=caller_uid,
            )
            # 调度器的防御检查发生在领取返回后，不能替代本事务提交前的协议核对。
            if (
                action is OutboxClaimActionV1.CLAIM_NEXT
                and task is not None
                and (
                    task.task_type.value != task_type
                    or task.state is not OutboxTaskStateV1.RUNNING
                    or task.database_claimed_at is None
                    or task.reconcile_only
                    or task.external_result_digest is not None
                )
            ):
                raise PostgresOutboxAdapterError("outbox_normal_claim_identity_mismatch")
            return task


class _PostgresClaimTransaction:
    """在一个 PostgreSQL 事务内持有待领取任务行锁并检查身份。"""

    def __init__(
        self,
        connection: AsyncPostgresTransactionConnectionPort,
        task_type: OutboxTaskTypeV1,
        *, reconcile_only: bool = True,
    ) -> None:
        self._reconcile_only = reconcile_only
        self._connection = connection
        self._task_type = task_type
        self._inspected: OutboxTaskV1 | None = None
        self._inspect_called = False
        self._claim_called = False

    async def inspect_due(self) -> OutboxTaskV1 | None:
        """只调用一次无状态变更检查，并把行锁保留到事务退出。"""

        if self._inspect_called:
            raise PostgresOutboxAdapterError("outbox_reconcile_inspect_repeated")
        self._inspect_called = True
        candidate = await _claim_one(
            self._connection,
            action=(
                OutboxClaimActionV1.INSPECT_RECONCILE_DUE if self._reconcile_only else OutboxClaimActionV1.INSPECT_NEXT
            ),
            task_type=self._task_type.value,
            caller_uid=None,
        )
        if candidate is not None and candidate.task_type is not self._task_type:
            raise PostgresOutboxAdapterError("outbox_reconcile_inspection_task_type_mismatch")
        self._inspected = candidate
        return candidate

    async def claim_inspected(self, candidate: OutboxTaskV1) -> OutboxTaskV1:
        """领取刚由本事务锁定的同一行，任一身份变化都使整个上下文回滚。"""

        if not self._inspect_called or self._inspected is None or candidate != self._inspected or self._claim_called:
            raise PostgresOutboxAdapterError("outbox_reconcile_candidate_not_inspected")
        self._claim_called = True
        claimed = await _claim_one(
            self._connection,
            action=(
                OutboxClaimActionV1.RECONCILE_NEXT if self._reconcile_only else OutboxClaimActionV1.CLAIM_INSPECTED
            ),
            task_type=self._task_type.value,
            caller_uid=None,
        )
        if claimed is None:
            raise PostgresOutboxAdapterError("outbox_reconcile_claim_missing")
        if not self._reconcile_only:
            try:
                DeletionClaimInspectionV1.from_task(candidate).require_claimed_task(claimed)
            except ValueError as error:
                raise PostgresOutboxAdapterError("deletion_claim_identity_mismatch") from error
            return claimed
        if (
            _persisted_task_identity(claimed) != _persisted_task_identity(candidate)
            or claimed.state is not OutboxTaskStateV1.RUNNING
            or claimed.external_result_digest is not None
        ):
            raise PostgresOutboxAdapterError("outbox_reconcile_claim_identity_mismatch")
        expected_payload = candidate.payload_object()
        reconciliation = expected_payload.get("reconciliation")
        if not isinstance(reconciliation, dict):
            raise PostgresOutboxAdapterError("outbox_reconcile_claim_identity_mismatch")
        # 受控函数保留原始 claimed_at，只把本次执行标记为只读对账，不允许更换业务输入。
        reconciliation["reconcile_only"] = True
        if canonical_json_bytes_v1(claimed.payload_object()) != canonical_json_bytes_v1(expected_payload):
            raise PostgresOutboxAdapterError("outbox_reconcile_claim_identity_mismatch")
        return claimed

    async def complete_inspected(self, task: OutboxTaskV1, completion: OutboxTaskCompletionV1) -> OutboxTaskV1:
        if (self._reconcile_only or not self._claim_called or self._inspected is None
                or task.outbox_ref != self._inspected.outbox_ref or task.task_type is not OutboxTaskTypeV1.DELETION):
            raise PostgresOutboxAdapterError("deletion_claim_identity_mismatch")
        return await _complete_on_connection(self._connection, task, completion)


async def _complete_on_connection(
    connection: AsyncPostgresTransactionConnectionPort, task: OutboxTaskV1, completion: OutboxTaskCompletionV1,
) -> OutboxTaskV1:
    """在调用方的写事务内核受控完成函数的完整回执，失败由同一事务回滚。"""
    if not isinstance(task, OutboxTaskV1) or not isinstance(completion, OutboxTaskCompletionV1):
        raise PostgresOutboxAdapterError("outbox_completion_contract_invalid")
    verified_json = canonical_json_bytes_v1(completion.verified_result_object()).decode("utf-8")
    async with connection.cursor() as cursor:
        await cursor.execute(
            """
            SELECT outbox_ref, space_ref, operation_ref, task_type, payload,
                   payload_canonical_bytes, payload_digest, state, attempt_count,
                   next_attempt_at, external_result_digest, created_at, completed_at
              FROM kb_control.complete_outbox_task_v1(
                  %s, %s, %s, %s::jsonb, %s, %s
              )
            """,
            (
                task.outbox_ref,
                completion.terminal_state.value,
                completion.external_result_digest,
                verified_json,
                completion.verified_persistence_bytes,
                None,
            ),
        )
        row = await cursor.fetchone()
        # 返回行的领域解码和任务身份核对属于同一写事务；拒绝必须触发回滚。
        completed = _task_from_row(row)
        if completed is None or completed.outbox_ref != task.outbox_ref:
            raise PostgresOutboxAdapterError("outbox_completion_identity_invalid")
        if completed.task_type is not task.task_type:
            raise PostgresOutboxAdapterError("outbox_completion_task_type_mismatch")
        if _persisted_task_identity(completed) != _persisted_task_identity(task):
            raise PostgresOutboxAdapterError("outbox_completion_identity_invalid")
        if (
            completed.state is not completion.terminal_state
            or completed.external_result_digest != completion.external_result_digest
        ):
            raise PostgresOutboxAdapterError("outbox_completion_result_mismatch")
        # 成功时 SQL 只附加本次验证结果；重试时刻与完成时刻仍由数据库决定。
        expected_payload = task.payload_object()
        if (completion.terminal_state is OutboxTaskStateV1.SUCCEEDED
                or completion.terminal_state is OutboxTaskStateV1.FAILED
                and completion.verified_result_object().get("terminated_incomplete") is True):
            expected_payload["server_verified_result"] = completion.verified_result_object()
        if canonical_json_bytes_v1(completed.payload_object()) != canonical_json_bytes_v1(expected_payload):
            raise PostgresOutboxAdapterError("outbox_completion_payload_mismatch")
        return completed


def _persisted_task_identity(task: OutboxTaskV1) -> tuple[object, ...]:
    """提取完成与对账都不得更改的身份列；可变状态、结果和载荷按各动作另行核对。"""

    return (
        task.outbox_ref,
        task.space_ref,
        task.operation_ref,
        task.task_type,
        task.attempt_count,
        task.created_at,
        task.payload_canonical_bytes,
        task.payload_digest,
    )


async def _claim_one(
    connection: AsyncPostgresTransactionConnectionPort,
    *,
    action: OutboxClaimActionV1,
    task_type: str,
    caller_uid: int | None,
) -> OutboxTaskV1 | None:
    """恢复领取函数的完整十三列，不接受 SELECT 基础表补读。"""

    async with connection.cursor() as cursor:
        await cursor.execute(
            """
            SELECT outbox_ref, space_ref, operation_ref, task_type, payload,
                   payload_canonical_bytes, payload_digest, state, attempt_count,
                   next_attempt_at, external_result_digest, created_at, completed_at
              FROM kb_control.claim_outbox_task_v1(%s, %s, %s)
            """,
            (action.value, task_type, caller_uid),
        )
        row = await cursor.fetchone()
    return _task_from_row(row)


def _task_from_row(row: Sequence[object] | None) -> OutboxTaskV1 | None:
    """把受控函数唯一行转换为严格领域任务。"""

    if row is None:
        return None
    if len(row) != 13:
        raise PostgresOutboxAdapterError("outbox_database_row_column_count_invalid")
    try:
        return OutboxTaskV1(
            outbox_ref=str(row[0]),
            space_ref=None if row[1] is None else str(row[1]),
            operation_ref=str(row[2]),
            task_type=OutboxTaskTypeV1(str(row[3])),
            payload=_require_mapping(row[4]),
            payload_canonical_bytes=_optional_bytes(row[5], field_name="payload_canonical_bytes"),
            payload_digest=_optional_bytes(row[6], field_name="payload_digest"),
            state=OutboxTaskStateV1(str(row[7])),
            attempt_count=_require_int(row[8], field_name="attempt_count"),
            next_attempt_at=_optional_datetime(row[9], field_name="next_attempt_at"),
            external_result_digest=_optional_bytes(row[10], field_name="external_result_digest"),
            created_at=_require_datetime(row[11], field_name="created_at"),
            completed_at=_optional_datetime(row[12], field_name="completed_at"),
        )
    except (ValueError, KnowledgeOutboxContractError):
        raise PostgresOutboxAdapterError("outbox_database_row_identity_invalid") from None


def _require_mapping(value: object) -> Mapping[str, object]:
    """拒绝 JSONB 不是文本键对象。"""

    if not isinstance(value, Mapping):
        raise PostgresOutboxAdapterError("outbox_payload_database_value_invalid")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise PostgresOutboxAdapterError("outbox_payload_database_value_invalid")
        result[key] = nested
    return result


def _optional_bytes(value: object, *, field_name: str) -> bytes | None:
    """规范化 psycopg 返回的 bytea 字段。"""

    if value is None:
        return None
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value)
    raise PostgresOutboxAdapterError(f"{field_name}_database_value_invalid")


def _require_int(value: object, *, field_name: str) -> int:
    """拒绝 bool 或非整数数据库固定字段集。"""

    if type(value) is not int:
        raise PostgresOutboxAdapterError(f"{field_name}_database_value_invalid")
    return value


def _require_datetime(value: object, *, field_name: str) -> datetime:
    """恢复必填 timestamptz。"""

    if not isinstance(value, datetime):
        raise PostgresOutboxAdapterError(f"{field_name}_database_value_invalid")
    return value


def _optional_datetime(value: object, *, field_name: str) -> datetime | None:
    """恢复可空 timestamptz。"""

    return None if value is None else _require_datetime(value, field_name=field_name)


__all__ = ["PostgresOutboxAdapterError", "PostgresOutboxTaskRepository"]
