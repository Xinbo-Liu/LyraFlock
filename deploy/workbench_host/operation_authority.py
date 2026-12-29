"""固定宿主入口从原账号读取当前身份，并由共享知识核心核对原操作权限上限。"""

import asyncio
import json
import os
import sys
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from app.composition.workbench.installation import knowledge_host, load_bound_installation
from business_workbench.operation_access import WorkbenchOperationAuthority
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.outbox import require_sha256_text_v1
from lyraflock_server.native.application_database import open_account_reader


async def resolve_operation_authority(
    request: dict[str, object], *, installation_file: Path
) -> ManagementAccessContextV1 | None:
    """按原部署与受理关联读取当前权限；直接关联缺失时核对发布父关系，离线 broker 不连接数据库或决定知识权限。"""
    if set(request) != {"operation_ref", "request_digest", "deployment_identity"}:
        raise ValueError("operation_authority_request_invalid")
    operation = require_uuidv7_v1(request["operation_ref"], field_name="operation_ref")
    digest = require_sha256_text_v1(request["request_digest"], field_name="request_digest")
    installation = load_bound_installation(installation_file)
    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        if request["deployment_identity"] != paths.input_identity():
            raise ValueError("operation_authority_deployment_mismatch")
        async with open_account_reader(installation) as accounts:
            catalog = PostgresPublicationRepositoryV1(host_control=PostgresHostControlBindingV1(paths))
            return await WorkbenchOperationAuthority(accounts, catalog.parent).resolve(
                operation_ref=operation, request_digest=digest,
            )


def main(*, installation_file: Path) -> int:
    """单次私有管道交付当前权限交集；异常只记录有界调用位置，不回显账号或凭据。"""
    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 1:
        return 2
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            return 2
        request = loads_strict_json(raw.decode("utf-8"))
        if not isinstance(request, dict):
            return 2
        authority = asyncio.run(resolve_operation_authority(request, installation_file=installation_file))
        print(
            json.dumps(
                {
                    "operation_ref": request["operation_ref"],
                    "request_digest": request["request_digest"],
                    "authority": None if authority is None else authority.to_json_object(),
                }
            )
        )
    except Exception as error:
        write_failure_location_v1(error)
        return 1
    return 0
