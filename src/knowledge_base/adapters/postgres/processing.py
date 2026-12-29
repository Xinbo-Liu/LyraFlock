"""通过固定只读函数聚合文件处理事实，不在适配器维护第二套任务状态。"""

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.postgres.connection import open_postgres_async_transaction_connection
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_read_errors_v1
from knowledge_base.adapters.postgres.management_catalog import decode_processing_page_v1, decode_processing_stages_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.processing import ProcessingBucketV1, ProcessingPageV1, ProcessingStagesV1


class PostgresProcessingReaderV1:
    """每次读取使用短只读事务；不调用 systemd、模型或执行器。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None = None,
        host_control: PostgresHostControlBindingV1 | None = None,
    ) -> None:
        self._endpoints, self._host_control = endpoints, host_control

    async def _read(self, statement: str, parameters: tuple[object, ...]) -> object:
        """只接受本模块固定语句，限定读取时间并保持原数据库错误分类。"""
        with postgres_read_errors_v1():
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.CONTROL_SERVICE,
                    endpoints=self._endpoints,
                    host_control=self._host_control,
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute(statement, parameters)
                row = await cursor.fetchone()
        if row is None or len(row) != 1:
            raise KnowledgeContractError("processing_record_invalid")
        return row[0]

    async def page(
        self,
        space_ref: str,
        *,
        authority: ManagementAccessContextV1,
        bucket: ProcessingBucketV1,
        command_type: str | None = None,
        source_ref: str | None = None,
        after_ref: str | None = None,
    ) -> ProcessingPageV1:
        """由数据库先授权和筛选，再按稳定操作身份分页。"""
        return decode_processing_page_v1(
            await self._read(
                "SELECT kb_control.read_processing_page_v1(%s,%s::jsonb,%s,%s,%s,%s)",
                (
                    space_ref,
                    canonical_json_bytes_v1(authority.to_json_object()).decode(),
                    bucket,
                    command_type,
                    source_ref,
                    after_ref,
                ),
            )
        )

    async def stages(
        self,
        operation_ref: str,
        *,
        authority: ManagementAccessContextV1,
        after_ref: str | None = None,
    ) -> ProcessingStagesV1:
        """阶段历史及 outbox 均按原操作授权，不能用阶段引用绕过可见范围。"""
        return decode_processing_stages_v1(
            await self._read(
                "SELECT kb_control.read_processing_stages_v1(%s,%s::jsonb,%s)",
                (operation_ref, canonical_json_bytes_v1(authority.to_json_object()).decode(), after_ref),
            )
        )
