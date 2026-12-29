"""以工作台服务身份只读核对首次管理员，供受管启动命令调用。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from app.composition.workbench.installation import load_bound_installation
from app.infrastructure.postgres import PostgresError
from business_workbench.accounts import AccountError
from lyraflock_server.native.application_database import open_account_store


async def require_initialized_admin(*, installation_file: Path) -> None:
    """仅消费固定安装记录与现有账户库，缺失、空库和结构漂移均失败。"""
    installation = load_bound_installation(installation_file)
    async with open_account_store(installation) as accounts:
        await accounts.require_initialized_admin()


def main(*, installation_file: Path) -> int:
    """不创建账户库，也不向宿主返回账户名或数据库细节。"""
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise ValueError("workbench_admin_readiness_identity_invalid")
        asyncio.run(require_initialized_admin(installation_file=installation_file))
    except (OSError, ValueError, PostgresError) as error:
        reason = (
            "workbench_admin_not_initialized"
            if isinstance(error, AccountError) and error.reason == "account_not_initialized"
            else "workbench_admin_readiness_unavailable"
        )
        print(json.dumps({"reason": reason}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(2)
