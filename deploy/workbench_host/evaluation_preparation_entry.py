"""固定 systemd 单元执行评测拟稿，参数只有原操作引用，安装配置不由调用者选择。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.runtime_layout import WORKBENCH_PREVIEW_HELPER_PATH
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from app.composition.workbench.installation import knowledge_host, load_bound_installation
from business_workbench.accounts import AccountError
from business_workbench.operation_access import WorkbenchOperationAccess
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.evaluation_preparation import PostgresEvaluationPreparationRepositoryV1
from knowledge_base.adapters.postgres.evaluation_storage import PostgresEvaluationDefinitionRepositoryV1
from knowledge_base.adapters.postgres.preview import PostgresMaterialPreviewCatalogV1
from knowledge_base.application.evaluation_preparation import execute_evaluation_preparation
from lyraflock_server.native.application_database import open_account_reader
from lyraflock_server.native.material_reader import host_material_reader


async def run_preparation(operation_ref: str, *, installation_file: Path) -> None:
    """先核对实际受理者；清理与失败记录不依赖已经失效的浏览器登录。"""
    installation = load_bound_installation(installation_file)
    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        binding = PostgresHostControlBindingV1(paths)
        preparations = PostgresEvaluationPreparationRepositoryV1(host_control=binding)
        async with open_account_reader(installation) as accounts:
            operations = PostgresControlOperationRepository(host_control=binding)
            digest = await operations.read_operation_request_digest(operation_ref)
            actor = await accounts.read_operation_actor(operation_ref=operation_ref, request_digest=digest)
            authority = WorkbenchOperationAccess(accounts, operation_ref=operation_ref, actor=actor)

            catalog = PostgresMaterialPreviewCatalogV1(host_control=binding)
            await execute_evaluation_preparation(
                operation_ref,
                expected_request_digest=digest,
                preparations=preparations,
                definitions=PostgresEvaluationDefinitionRepositoryV1(host_control=binding),
                catalog=catalog,
                current=authority.current_snapshot,
                utc_now=lambda: datetime.now(UTC),
                segments=host_material_reader(
                    installation.application_instance_resources.host_path(WORKBENCH_PREVIEW_HELPER_PATH)
                ).segments,
                expected_adapter_error=lambda error: isinstance(error, AccountError),
            )


def main(*, installation_file: Path) -> int:
    """只向日志输出固定原因与代码位置，不打印资料、请求载荷或异常正文。"""
    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 2:
        return 2
    try:
        operation_ref = require_uuidv7_v1(sys.argv[1], field_name="operation_ref")
        asyncio.run(run_preparation(operation_ref, installation_file=installation_file))
    except BaseException as error:
        print(json.dumps({"reason": "evaluation_preparation_failed"}), file=sys.stderr)
        write_failure_location_v1(error)
        return 1
    return 0
