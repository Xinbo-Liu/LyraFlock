"""供原生工作台与账号命令使用的运行角色数据库。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from app.composition.workbench.installation import WorkbenchInstallation
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from business_workbench.accounts import AccountOperationReader, AccountStore
from lyraflock_server.runtime_storage import WorkbenchDomain, require_database_binding, runtime_database

if TYPE_CHECKING:
    from business_workbench.uploads import UploadStore


@asynccontextmanager
async def open_application_database(
    installation: WorkbenchInstallation,
    domain: WorkbenchDomain,
    *,
    read_only: bool = False,
) -> AsyncIterator[PostgresDatabase]:
    """单次宿主动作拥有自己的池；只读helper使用独立root Secret和只读数据库角色。"""
    if read_only:
        from agent_contracts.deployment.postgres_roles import application_role_contracts

        role = next((name for name, contract in application_role_contracts("workbench").items()
                     if contract == (domain, "read_only")
                     and hasattr(installation.application_postgres_secrets, name)), None)
        if role is None:
            raise ValueError("workbench_postgres_readonly_domain_invalid")
        path = getattr(installation.application_postgres_secrets, role)
        database = PostgresDatabase(await asyncio.to_thread(load_postgres_profile, path))
        require_database_binding(database, installation, domain, read_only=True)
    else:
        database = runtime_database(installation, domain)
    async with database:
        require_database_binding(database, installation, domain, read_only=read_only)
        yield database


@asynccontextmanager
async def open_account_reader(installation: WorkbenchInstallation) -> AsyncIterator[AccountOperationReader]:
    """后台授权只取得身份域SELECT角色，运行时绝不创建账号或重写元数据。"""
    async with open_application_database(installation, "wb_identity", read_only=True) as database:
        reader = AccountOperationReader(database)
        await reader.astart()
        yield reader


@asynccontextmanager
async def open_account_store(installation: WorkbenchInstallation) -> AsyncIterator[AccountStore]:
    """受管账号引导和恢复使用本实例运行角色，池不逃逸到另一事件循环。"""
    async with open_application_database(installation, "wb_identity") as database:
        store = AccountStore(database)
        await store.astart()
        yield store


@asynccontextmanager
async def open_upload_store(
    installation: WorkbenchInstallation,
    *,
    read_only: bool = False,
) -> AsyncIterator[UploadStore]:
    """root发布helper仅读取运行端预先领取的资格；写入由应用运行角色或明确维护入口拥有。"""
    from business_workbench.uploads import UploadStore

    async with open_application_database(installation, "wb_upload", read_only=read_only) as database:
        store = UploadStore(installation.data_root / "uploads", database)
        await store.astart()
        yield store
