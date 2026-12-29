"""按工作台身份读取原操作、请求和当前账号权限。只返回派发需要的有限字段。"""

import asyncio
import sys

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from business_workbench.accounts import AccountOperationReader
from business_workbench.operation_access import WorkbenchOperationAuthority
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.operation_authority import PostgresOperationAuthorityGuardV1
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.domain.governance.control import OperationCommandTypeV1, OperationStateV1
from lyraflock_server.runtime_storage import require_database_binding, runtime_database


async def read(action: str, operation_ref: str, digest: str | None = None) -> dict[str, object] | None:
    require_uuidv7_v1(operation_ref, field_name="operation_ref")
    config = OciWorkbenchConfiguration.load()
    endpoints = config.knowledge_service_endpoints
    if endpoints is None:
        raise ValueError("knowledge_not_configured")
    database = runtime_database(config, "wb_identity")
    async with database:
        require_database_binding(database, config, "wb_identity", read_only=False)
        probe = WorkbenchOperationAuthority(AccountOperationReader(database), PostgresPublicationRepositoryV1(
            endpoints=endpoints).parent)
        if action == "authority" and digest is not None:
            subject = await probe.resolve(operation_ref=operation_ref, request_digest=digest)
            return None if subject is None else subject.to_json_object()
        commands = {"import": OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
                    "build": OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD}
        if action not in commands or digest is not None:
            raise ValueError("operation_query_invalid")
        status = await PostgresControlOperationRepository(endpoints=endpoints).read_operation_status(operation_ref)
        if status.operation_ref != operation_ref or status.command_type is not commands[action]:
            raise ValueError("operation_identity_mismatch")
        if status.state in {OperationStateV1.ACCEPTED, OperationStateV1.RUNNING, OperationStateV1.RESULT_UNKNOWN}:
            await PostgresOperationAuthorityGuardV1(
                endpoints=endpoints, profile=PostgresCredentialProfileV1.CONTROL_SERVICE, probe=probe,
            ).verify(operation_ref)
        return {"state": status.state.value}


if __name__ == "__main__":
    try:
        result = asyncio.run(read(*sys.argv[1:]))
        sys.stdout.buffer.write(b"null" if result is None else canonical_json_bytes_v1(result))
    except Exception as error:
        from agent_contracts.observability.failure_location import write_failure_location_v1

        write_failure_location_v1(error)
        raise SystemExit(1) from None
