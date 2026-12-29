"""在 OCI 实例的维护租约内准备模型或按安装方交付的口令初始化管理员。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from pydantic import SecretStr

from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_RUNTIME_TARGET
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.schemas.common import StrictSchema
from business_workbench.accounts import AccountStore
from lyraflock_server.runtime_settings import manage_bound_models
from lyraflock_server.runtime_storage import require_database_binding, runtime_database


class _InitialAccount(StrictSchema):
    username: str
    password: SecretStr
    organization_context_ref: str
    department_ref: str


async def _initialize(config: OciWorkbenchConfiguration, account: _InitialAccount) -> None:
    async with runtime_database(config, "wb_identity") as database:
        require_database_binding(database, config, "wb_identity", read_only=False)
        accounts = AccountStore(database)
        await accounts.astart()
        scope = {"organization_context_ref": account.organization_context_ref, "department_ref": account.department_ref}
        password = account.password.get_secret_value()
        if await accounts.is_initialized():
            if not await accounts.matches_initial_credentials(account.username, password, **scope):
                raise ValueError("workbench_bootstrap_account_mismatch")
        else:
            await accounts.initialize(account.username, password, **scope)


def main() -> int:
    """prepare-models 只读实例配置，管理员凭据通过有界标准输入交付。"""
    if sys.argv[1:] not in ([], ["prepare-models"]):
        return 2
    try:
        account = None
        if not sys.argv[1:]:
            raw = sys.stdin.buffer.read(4097)
            if not raw or len(raw) > 4096:
                raise ValueError("workbench_bootstrap_input_invalid")
            account = _InitialAccount.model_validate_json(raw)
        config = OciWorkbenchConfiguration.load()
        with hold_bound_operation_lock(
            Path(OPERATION_LOCK_RUNTIME_TARGET), mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
        ):
            if account is None:
                receipt = asyncio.run(manage_bound_models(config, "prepare"))
                if receipt["exit_code"] != 0:
                    raise ValueError(receipt["error_code"])
            else:
                asyncio.run(_initialize(config, account))
    except Exception as error:
        from agent_contracts.observability.failure_location import write_failure_location_v1

        # 错误定位仅使用代码位置，异常正文可能包含输入凭据。
        write_failure_location_v1(error)
        print("workbench_bootstrap_failed", file=sys.stderr)
        return 1
    print(json.dumps({"instance": config.storage_instance_id, "generation": config.storage_generation, "ready": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
