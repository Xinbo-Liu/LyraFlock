"""评测准备复用原操作表；独占连接只持会话锁，读文件时没有长事务或空间行锁。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
    postgres_async_transaction_cursor_v1,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_command_errors_v1, postgres_read_errors_v1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresCursorPort, AsyncPostgresTransactionConnectionPort
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.evaluation.dataset_assets import EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.preparation import (
    EvaluationPreparationClaimV1,
    EvaluationPreparationRequestV1,
    EvaluationPreparationResultV1,
)
from knowledge_base.ports.evaluation_preparation import EvaluationPreparationWorkPortV1


def _bytes(value: object) -> bytes:
    """驱动的 bytea 只允许原始字节，不转换任意对象的字符串表示。"""
    if not isinstance(value, bytes | memoryview):
        raise KnowledgeContractError("evaluation_preparation_record_invalid")
    return bytes(value)


def _result(raw: object) -> EvaluationPreparationResultV1 | None:
    """准备结果只委托领域 owner 解码；适配器不维护第二份字段或类型清单。"""
    if raw is None:
        return None
    try:
        return EvaluationPreparationResultV1.from_canonical_bytes(_bytes(raw))
    except KnowledgeContractError as error:
        raise KnowledgeContractError("evaluation_preparation_record_invalid") from error


class PostgresEvaluationPreparationRepositoryV1:
    """只调用固定控制函数；过程元数据不进入工作台账户数据库。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None = None,
        host_control: PostgresHostControlBindingV1 | None = None,
    ) -> None:
        self._endpoints, self._host_control = endpoints, host_control

    @asynccontextmanager
    async def _transaction(self, *, write: bool = False) -> AsyncIterator[AsyncPostgresCursorPort]:
        """元数据操作独立提交；正文与分词处理发生在此短事务之外。"""
        with postgres_command_errors_v1() if write else postgres_read_errors_v1():
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.CONTROL_SERVICE,
                    endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                if not write:
                    await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                yield cursor

    async def accept(
        self, request: EvaluationPreparationRequestV1, *, caller_uid: int,
        authority: ManagementAccessContextV1 | None = None,
    ) -> None:
        """受理绑定服务端主体；重传沿相同摘要及主体读取原操作，不推进评测集头部。"""
        async with self._transaction(write=True) as cursor:
            await cursor.execute(
                "SELECT kb_control.accept_evaluation_preparation_v1(%s,%s,%s::jsonb)",
                (request.canonical_bytes, caller_uid, None if authority is None else
                 canonical_json_bytes_v1(authority.to_json_object()).decode("utf-8")),
            )

    @asynccontextmanager
    async def claim(self, operation_ref: str) -> AsyncIterator[EvaluationPreparationWorkPortV1 | None]:
        """领取事务立即结束，连接退出自动释放原操作的会话锁。"""
        with postgres_command_errors_v1():
            async with open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints, host_control=self._host_control
            ) as connection:
                async with connection.transaction(), connection.cursor() as cursor:
                    await cursor.execute("SET LOCAL statement_timeout='3s'")
                    await cursor.execute(
                        "SELECT * FROM kb_control.claim_evaluation_preparation_v1(%s)", (operation_ref,),
                    )
                    row = await cursor.fetchone()
                if row is None:
                    yield None
                else:
                    if len(row) != 3 or not isinstance(row[1], datetime) or row[1].tzinfo is None:
                        raise KnowledgeContractError("evaluation_preparation_record_invalid")
                    request = EvaluationPreparationRequestV1.from_canonical_bytes(_bytes(row[0]))
                    if request.operation_ref != operation_ref:
                        raise KnowledgeContractError("evaluation_preparation_record_invalid")
                    yield _PreparationWork(connection, EvaluationPreparationClaimV1(request, row[1], _result(row[2])))

    async def read(
        self,
        operation_ref: str,
        *,
        organization_context_ref: str,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> tuple[EvaluationPreparationRequestV1, EvaluationPreparationResultV1 | None]:
        """不展开任何资料或评测正文，供页面按原操作核对实际保存范围。"""
        async with self._transaction() as cursor:
            await cursor.execute(
                "SELECT * FROM kb_control.read_evaluation_preparation_v1(%s,%s,%s)",
                (operation_ref, organization_context_ref, list(effective_scope_refs)),
            )
            row = await cursor.fetchone()
        if row is None or len(row) != 2:
            raise KnowledgeContractError("evaluation_preparation_unavailable")
        return EvaluationPreparationRequestV1.from_canonical_bytes(_bytes(row[0])), _result(row[1])


class _PreparationWork:
    """只使用领取时的连接；连接断开后不另开连接写入可能已被接续的操作。"""

    def __init__(self, connection: AsyncPostgresTransactionConnectionPort, value: EvaluationPreparationClaimV1) -> None:
        self._connection, self.value = connection, value

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncPostgresCursorPort]:
        """每次元数据写入独立提交，正文读取和持久保存不占用事务。"""
        with postgres_command_errors_v1():
            async with postgres_async_transaction_cursor_v1(self._connection) as cursor:
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                yield cursor

    async def bind_definition(
        self, definition: EvaluationDatasetDefinitionV1, result: EvaluationPreparationResultV1
    ) -> None:
        """登记定义的事务同时绑定准备操作，不留下无法定位的半份草稿。"""
        if definition.identity_digest != result.definition_digest:
            raise KnowledgeContractError("evaluation_preparation_result_invalid")
        async with self._transaction() as cursor:
            await cursor.execute(
                "SELECT kb_control.bind_evaluation_preparation_definition_v1(%s,%s,%s)",
                (self.value.request.operation_ref, definition.canonical_bytes, result.canonical_bytes),
            )

    async def finish(self, *, failure_code: str | None = None, unknown: bool = False) -> None:
        """存储核对实际内容完整性，不能只凭 Python 正常退出标为已完成。"""
        async with self._transaction() as cursor:
            await cursor.execute(
                "SELECT kb_control.finish_evaluation_preparation_v1(%s,%s,%s)",
                (self.value.request.operation_ref, failure_code, unknown),
            )
