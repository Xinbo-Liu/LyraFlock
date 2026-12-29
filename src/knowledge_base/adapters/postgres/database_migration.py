"""使用 migrator 身份安装或核对当前知识库目录及说明。"""

from __future__ import annotations

import asyncio
import hmac

from knowledge_base.adapters.postgres.connection import open_postgres_transaction_connection
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.descriptions import sync_postgres_descriptions
from knowledge_base.adapters.postgres.migrations import (
    locked_catalog_identity_digest,
    locked_migration_identity,
    migration_result_identity_digest,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.foundation.version import require_release_selected_knowledge_contract_baseline_v1
from knowledge_base.domain.governance.control import DatabaseMigrationBindingV1, DatabaseMigrationResultV1


class PostgresDatabaseMigrationAdapter:
    """以发布选定的基线身份安装空库或核对当前结构，拒绝已有目录漂移。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None) -> None:
        """绑定容器组合根已经核验的部署端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示本次 launcher 密封的固定服务端点；直接生产调用可省略。
        """
        self._endpoints = endpoints

    async def migrate_database(self, binding: DatabaseMigrationBindingV1) -> DatabaseMigrationResultV1:
        """在线程中安装空业务目录或核对当前结构，不在应用启动时执行。

        参数:
            binding（DatabaseMigrationBindingV1）表示当前发布已认证的 DDL、目录和制品身份。

        返回:
            DatabaseMigrationResultV1: 分别返回结构采用结果、完整目录身份、说明摘要及实际说明变更数。
        """

        return await asyncio.to_thread(self._migrate_sync, binding)

    def _migrate_sync(self, binding: DatabaseMigrationBindingV1) -> DatabaseMigrationResultV1:
        """在任何 Secret、DNS 或数据库动作前复核基线与当前 DDL 身份。"""

        require_current_database_migration_binding_v1(binding)
        with open_postgres_transaction_connection(
            PostgresCredentialProfileV1.MIGRATOR,
            endpoints=self._endpoints,
        ) as connection, connection.transaction():
            descriptions = sync_postgres_descriptions(connection, apply=True, allow_initial=True)
            result = descriptions.structure
            _require_migration_identity_v1(
                binding,
                artifact_version=result.identity.artifact_version,
                filename=result.identity.filename,
                sha256_hex=result.identity.sha256,
            )
            catalog_identity_digest = migration_result_identity_digest(result)
            if not hmac.compare_digest(
                binding.locked_catalog_identity_digest,
                catalog_identity_digest,
            ):
                raise RuntimeError("数据库迁移后的目录身份与锁定值不一致")
        return DatabaseMigrationResultV1(
            binding=binding,
            applied=result.status == "applied",
            catalog_identity_digest=catalog_identity_digest,
            description_digest=bytes.fromhex(descriptions.description_digest.removeprefix("sha256:")),
            description_changed_count=descriptions.applied_count,
        )


def require_current_database_migration_binding_v1(binding: DatabaseMigrationBindingV1) -> None:
    """复核显式输入基线及当前唯一 DDL 与锁定 PostgreSQL 目录身份。

    参数:
        binding（DatabaseMigrationBindingV1）表示 launcher 注入且必须与当前包内迁移资源一致的绑定。
    """

    if not isinstance(binding, DatabaseMigrationBindingV1):
        raise RuntimeError("数据库迁移缺少冻结绑定")
    try:
        require_release_selected_knowledge_contract_baseline_v1(binding.version_baseline)
    except ValueError:
        raise RuntimeError("数据库迁移知识合同基线与发布选择不一致") from None
    expected = locked_migration_identity()
    _require_migration_identity_v1(
        binding,
        artifact_version=expected.artifact_version,
        filename=expected.filename,
        sha256_hex=expected.sha256,
    )
    locked_catalog_digest = locked_catalog_identity_digest()
    if not hmac.compare_digest(
        binding.locked_catalog_identity_digest,
        locked_catalog_digest,
    ):
        raise RuntimeError("数据库迁移锁定 PostgreSQL 目录身份与已验证绑定不一致")


def _require_migration_identity_v1(
    binding: DatabaseMigrationBindingV1,
    *,
    artifact_version: str,
    filename: str,
    sha256_hex: str,
) -> None:
    """拒绝生产装配绑定、当前 DDL 与实际执行身份之间的任一不一致。"""

    if not (
        binding.migration_artifact_version == artifact_version
        and binding.migration_filename == filename
        and hmac.compare_digest(binding.ddl_sha256, "sha256:" + sha256_hex)
    ):
        raise RuntimeError("数据库迁移 DDL 身份与已验证绑定不一致")
