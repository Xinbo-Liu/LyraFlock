"""Web 角色的 PostgreSQL 连接池、实例绑定校验和存储生命周期。"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Literal

from app.composition.workbench.runtime_binding import WorkbenchRuntimeBinding
from app.infrastructure.postgres import PostgresDatabase, PostgresError

if TYPE_CHECKING:
    from app.infrastructure.async_io import BoundedBlockingIoRunner
    from business_workbench.accounts import AccountStore
    from business_workbench.ocr.store import OcrStore
    from business_workbench.uploads import UploadStore

WorkbenchDomain = Literal["app_core", "wb_identity", "wb_upload", "wb_ocr"]


def runtime_database(installation: WorkbenchRuntimeBinding, domain: WorkbenchDomain) -> PostgresDatabase:
    """只冻结已批准的Secret路径，不在ASGI装配或模块导入时进行I/O。"""
    path = getattr(installation.application_postgres_secrets, domain)
    if path is None:
        raise ValueError("application_database_role_not_enabled")
    return PostgresDatabase.from_secret(path, domain=domain, storage_generation=installation.storage_generation)


def require_database_binding(
    database: PostgresDatabase,
    installation: WorkbenchRuntimeBinding,
    domain: WorkbenchDomain,
    *,
    read_only: bool,
    maintenance: bool = False,
) -> None:
    """Secret自身有效仍不足以证明属于本实例，核对正式清单指定的全部逻辑身份。"""
    profile = database.profile
    if (profile.instance_id, profile.database_id, profile.storage_generation, profile.domain, profile.purpose) != (
        installation.storage_instance_id,
        installation.application_postgres_secrets.database_id,
        installation.storage_generation,
        domain,
        "maintenance" if maintenance else "read_only" if read_only else "runtime",
    ):
        raise PostgresError("workbench_postgres_installation_binding_mismatch")


class WorkbenchStorageLifecycle:
    """拥有工作台职责池及账本文件执行器；后台任务结束后才逆序释放。"""

    def __init__(self, installation: WorkbenchRuntimeBinding, accounts: AccountStore, uploads: UploadStore,
                 ocr: OcrStore, runner: BoundedBlockingIoRunner) -> None:
        self.installation, self.accounts, self.uploads = installation, accounts, uploads
        self.ocr, self.runner = ocr, runner

    async def astart(self) -> None:
        """先核职责身份和结构；OCR 消费者在共用账本通过认证后另行启动。"""
        bindings: tuple[tuple[PostgresDatabase, WorkbenchDomain], ...] = (
            (self.accounts.database, "wb_identity"),
            (self.uploads.database, "wb_upload"),
            (self.ocr.database, "wb_ocr"),
        )
        async with AsyncExitStack() as resources:
            resources.push_async_callback(self.runner.aclose)
            for database, _domain in bindings:
                resources.push_async_exit(database)
            for database, domain in bindings:
                await database.astart()
                require_database_binding(database, self.installation, domain, read_only=False)
            await self.accounts.astart()
            await self.uploads.astart()
            from business_workbench.ocr.schema import SCHEMA_FINGERPRINT, STORAGE_VERSION

            await self.ocr.database.validate_schema(domain="wb_ocr", version=STORAGE_VERSION,
                                                    fingerprint=SCHEMA_FINGERPRINT)
            await self.accounts.require_initialized_admin()
            resources.pop_all()

    async def aclose(self) -> None:
        """逐一关闭职责池，即使一个池关闭失败也继续回收其余池和文件执行器。"""
        async with AsyncExitStack() as resources:
            resources.push_async_callback(self.runner.aclose)
            resources.push_async_exit(self.accounts.database)
            resources.push_async_exit(self.uploads.database)
            resources.push_async_exit(self.ocr.database)
