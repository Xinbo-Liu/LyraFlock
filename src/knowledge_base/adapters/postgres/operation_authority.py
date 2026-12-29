"""由原数据库连接核对操作权限；离线认证端口只提供原主体的当前权限交集。"""

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import open_postgres_async_transaction_connection
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.operation_authority import (
    OperationAuthorityProbePortV1,
    OperationAuthorityRevoked,
    OperationAuthorityUnavailable,
)


class PostgresOperationAuthorityGuardV1:
    """已绑定主体必须重新核验；受信宿主维护的无主体操作保持原权限模型。"""

    def __init__(
        self, *, endpoints: KnowledgeServiceEndpointsV1, profile: PostgresCredentialProfileV1,
        probe: OperationAuthorityProbePortV1, host_control: PostgresHostControlBindingV1 | None = None,
    ) -> None:
        if profile not in (
            PostgresCredentialProfileV1.CONTROL_SERVICE, PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
        ):
            raise ValueError("operation_authority_profile_invalid")
        self._host_control = host_control
        self._endpoints, self._profile, self._probe = endpoints, profile, probe

    async def verify(self, operation_ref: str) -> None:
        """临时故障保留身份核验原因；确定失权才进入原业务拒绝和清理链。"""
        try:
            await self._verify_current_authority(operation_ref)
        except OperationAuthorityRevoked:
            raise
        except Exception as error:
            raise OperationAuthorityUnavailable() from error

    async def _verify_current_authority(self, operation_ref: str) -> None:
        """通过知识数据库连接核对原受理身份与认证端口返回的当前权限交集。"""
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        async with (
            open_postgres_async_transaction_connection(
                self._profile, endpoints=self._endpoints, host_control=self._host_control
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute("SET TRANSACTION READ ONLY")
            await cursor.execute("SET LOCAL statement_timeout='3s'")
            await cursor.execute(
                "SELECT request_digest,requires_actor,CASE WHEN NOT requires_actor THEN "
                "kb_control.current_operation_authority_allows_v1(%s,request_digest,NULL) END "
                "FROM kb_control.read_operation_authority_requirement_v1(%s)", (operation_ref, operation_ref),
            )
            row = await cursor.fetchone()
            if (row is None or len(row) != 3 or not isinstance(row[0], bytes | memoryview)
                    or len(row[0]) != 32 or type(row[1]) is not bool):
                raise KnowledgeContractError("operation_authority_record_invalid")
            if not row[1]:
                if row[2] is not True:
                    raise OperationAuthorityRevoked()
                return
            digest = bytes(row[0])
            authority = await self._probe.resolve(operation_ref=operation_ref, request_digest="sha256:" + digest.hex())
            if authority is None:
                raise OperationAuthorityRevoked()
            await cursor.execute(
                "SELECT kb_control.current_operation_authority_allows_v1(%s,%s,%s::jsonb)",
                (operation_ref, digest, canonical_json_bytes_v1(authority.to_json_object()).decode("utf-8")),
            )
            allowed = await cursor.fetchone()
            if allowed is None or len(allowed) != 1 or type(allowed[0]) is not bool:
                raise KnowledgeContractError("operation_authority_record_invalid")
            if not allowed[0]:
                raise OperationAuthorityRevoked()
