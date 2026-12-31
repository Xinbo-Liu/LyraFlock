"""显式 PostgreSQL 候选代次编排：准备、治理门禁与可恢复发布，不切换其他实例。"""

from __future__ import annotations

import hashlib
import os
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal

from agent_contracts.deployment.postgres_roles import application_role_contracts
from agent_contracts.deployment.storage.generation import StoragePhase, canonical_storage_generation_json_bytes
from agent_contracts.plugins.models import PluginDeploymentBinding
from agent_contracts.runtime.model_configuration import ModelRegistration
from app.infrastructure.async_io import BlockingIoRunnerPort
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresTransaction,
    datetime_from_microseconds,
    utc_microseconds,
)
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.postgres.migration import install_database
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.contracts import StorageLineage, TombstoneLedgerData
from app.infrastructure.storage.recovery.postgres_governance import recovery_governance_checkpoint
from app.infrastructure.storage.recovery.revocation_ledger import (
    RevocationFacts,
    read_revocation_facts,
    write_revocation_facts,
)
from app.infrastructure.storage.recovery.tombstone_ledger import read_tombstone_ledger, write_tombstone_ledger
from business_workbench.ocr.governance import replay_ocr_records
from business_workbench.storage_validation import sanitize_workbench_restore_in_transaction
from scripts.operations.application_schema import application_schema_bundles
from scripts.operations.storage_generation.models import GenerationBinding, PreparationIntent, StorageGenerationState
from scripts.operations.storage_generation.persistence import StorageStateConflict, StorageStateRepository
from scripts.operations.storage_generation.restore_validation import require_restore_evidence, validate_current_records
from scripts.operations.storage_generation.schema import collect_generation_binding


class StorageGenerationOperationError(RuntimeError):
    """只返回脱敏操作分类；失败不销毁来源、PGDATA或外部账本。"""


@dataclass(frozen=True, slots=True)
class GovernancePaths:
    """与恢复时间线独立的最新账本；不能用备份中的文件覆盖。"""

    deletion_ledger: Path
    revocation_ledger: Path
    key_file: Path

    def __post_init__(self) -> None:
        paths = (self.deletion_ledger, self.revocation_ledger, self.key_file)
        if len(set(paths)) != 3 or any(not item.is_absolute() for item in paths):
            raise ValueError("治理路径必须显式且互不相同")


class StorageGenerationService:
    """调用方必须全程持有资源清单指定的宿主操作锁，数据库限定为同一候选身份。"""

    def __init__(
        self, *, database: PostgresDatabase, control_root: Path,
        governance: GovernancePaths,
        deployment_kind: Literal["production", "workbench"], runner: BlockingIoRunnerPort,
        upload_root: Path,
        roles: Mapping[str, str] | None = None,
    ) -> None:
        if (database.profile.domain, database.profile.purpose) != (
            application_role_contracts(deployment_kind)["migration"]
        ):
            raise StorageGenerationOperationError("postgres_generation_migration_identity_required")
        if upload_root is None or not upload_root.is_absolute():
            raise StorageGenerationOperationError("postgres_generation_upload_root_required")
        self.database, self.governance, self.runner = database, governance, runner
        self.bundles, self.deployment_kind = application_schema_bundles(deployment_kind), deployment_kind
        self.upload_root = upload_root
        self.roles = dict(roles) if roles is not None else None
        self.state_repository = StorageStateRepository(control_root)

    async def read_state(self) -> StorageGenerationState:
        """通过受限文件执行器读取持久状态，不占用数据库事务。"""
        return await self.runner.run(self.state_repository.read)

    async def _require(self, revision: int) -> StorageGenerationState:
        current = await self.read_state()
        if type(revision) is not int or current.revision != revision:
            raise StorageStateConflict("PostgreSQL 状态 revision 已变化")
        return current

    async def _save(self, current: StorageGenerationState, **changes: object) -> StorageGenerationState:
        value = {**current.model_dump(), **changes, "revision": current.revision + 1}
        next_state = StorageGenerationState.model_validate(value)
        return await self.runner.run(partial(
            self.state_repository.compare_and_swap, expected_revision=current.revision, next_state=next_state,
        ))

    async def prepare_empty_generation(
        self, *, expected_revision: int, plugin_deployments: tuple[PluginDeploymentBinding, ...] = (),
        registered_models: tuple[ModelRegistration, ...] = (),
        registered_hostaddr: str | None = None,
    ) -> StorageGenerationState:
        """先登记准备意图，再原子安装数据库。动态端点可用已登记的原地址稳定意图，连接仍核实当前地址。"""
        current = await self._require(expected_revision)
        if current.phase not in {StoragePhase.EMPTY, StoragePhase.PREPARING}:
            raise StorageGenerationOperationError("postgres_generation_not_empty")
        from scripts.operations.runtime.application_postgres_roles import (
            application_grant_statements,
            grant_application_roles,
        )
        from scripts.operations.storage_generation.plugin_initialization import (
            initial_plugin_policies,
            initialize_plugin_policies,
        )

        key = await self.runner.run(partial(load_backup_key, self.governance.key_file))
        policies = initial_plugin_policies(plugin_deployments)
        profile = self.database.profile
        registered = profile
        if registered_hostaddr is not None:
            if profile.sslmode != "verify-full":
                raise StorageGenerationOperationError("postgres_generation_verified_host_required")
            registered = replace(profile, hostaddr=registered_hostaddr)
        inputs = {
            "profile": asdict(registered), "deployment_kind": self.deployment_kind,
            "schemas": [(item.domain, item.version, item.fingerprint, item.ddl, item.initialize is not None)
                        for item in self.bundles],
            "roles": self.roles,
            "grants": (application_grant_statements(self.deployment_kind, self.roles)
                       if self.roles is not None else None),
            "registered_models": [(ref, length, asdict(capabilities) if capabilities is not None else None)
                                  for ref, length, capabilities in registered_models],
            "plugins": [asdict(item) for item in plugin_deployments], "policies": policies,
            "governance": {name: str(path) for name, path in asdict(self.governance).items()},
            "governance_key_digest": hashlib.sha256(key).hexdigest(),
        }
        previous = current.preparation
        intent = PreparationIntent(
            preparation_ref=previous.preparation_ref if previous is not None else secrets.token_hex(32),
            created_at_us=previous.created_at_us if previous is not None else utc_microseconds(datetime.now(UTC)),
            generation_ref=profile.storage_generation, instance_ref=profile.instance_id,
            database_id=profile.database_id,
            deployment_kind=self.deployment_kind,
            inputs_digest="sha256:" + hashlib.sha256(canonical_storage_generation_json_bytes(inputs)).hexdigest(),
        )
        if current.phase is StoragePhase.EMPTY:
            current = await self._save(current, phase=StoragePhase.PREPARING, preparation=intent)
        elif previous != intent:
            raise StorageGenerationOperationError("postgres_generation_preparation_inputs_changed")

        if previous is None or not await self._preparation_committed(intent):
            core = next(bundle for bundle in self.bundles if bundle.domain == "app_core")

            from app.infrastructure.model_configuration import prepare_registered_models

            async def initialize_core(connection: PostgresTransaction) -> None:
                """保留核心域的安装回调，插件策略与核心结构共同提交。"""
                if core.initialize is not None:
                    await core.initialize(connection)
                await initialize_plugin_policies(connection, policies)
                await prepare_registered_models(connection, registered_models)

            async def finalize(connection: PostgresTransaction) -> None:
                """授权与准备归属回执均属于安装事务；失败不得留下半成品数据库。"""
                if self.roles is not None:
                    await grant_application_roles(connection, deployment_kind=self.deployment_kind, roles=self.roles)
                await connection.execute(
                    "UPDATE app_ops.database_identity SET preparation_digest=%s WHERE singleton=1", (intent.digest,),
                )

            bundles = tuple(replace(bundle, initialize=initialize_core) if bundle.domain == "app_core" else bundle
                            for bundle in self.bundles)
            await install_database(profile, deployment_kind=self.deployment_kind, bundles=bundles, finalize=finalize)
        await self.database.astart()
        binding = await self._collect("empty", None, state="unpublished")
        await self.runner.run(partial(self._prepare_ledgers, intent, key))
        return await self._save(current, phase=StoragePhase.PREPARED, preparation=None, prepared=binding)

    async def _preparation_committed(self, intent: PreparationIntent) -> bool:
        """在安装互斥内核对原事务回执；同名、同谱系或部分结构都不能代替准备归属。"""
        async with open_installation_transaction(self.database.profile) as connection:
            await connection.lock("app_ops_installation", self.database.profile.database_id)
            relation = await connection.fetch_one("SELECT to_regclass('app_ops.database_identity') AS identity")
            if relation is not None and relation["identity"] is None:
                return False
            receipt = await connection.fetch_one(
                "SELECT preparation_digest FROM app_ops.database_identity WHERE singleton=1"
            )
            if receipt is None or receipt["preparation_digest"] != intent.digest:
                raise StorageGenerationOperationError("postgres_generation_preparation_receipt_mismatch")
            return True

    def _prepare_ledgers(self, intent: PreparationIntent, key: bytes) -> None:
        """只补齐原准备中缺失的空账本，已有文件必须认证且与原意图完全一致。"""
        binding: StorageLineage = {"database_id": intent.database_id, "storage_generation": intent.generation_ref}
        created = datetime_from_microseconds(intent.created_at_us)
        deletions = TombstoneLedgerData(created, created, (), **binding)
        path = self.governance.deletion_ledger
        if path.exists() or path.is_symlink():
            if read_tombstone_ledger(path, key, **binding) != deletions:
                raise StorageGenerationOperationError("postgres_generation_preparation_deletions_changed")
        else:
            write_tombstone_ledger(path, key, deletions, replace_existing=False,
                expected_owner_uid=path.parent.stat(follow_symlinks=False).st_uid if os.name == "posix" else None)
        revocations = RevocationFacts(intent.database_id, intent.generation_ref, 0, ())
        path = self.governance.revocation_ledger
        if path.exists() or path.is_symlink():
            if read_revocation_facts(path, key, **binding) != revocations:
                raise StorageGenerationOperationError("postgres_generation_preparation_revocations_changed")
        else:
            write_revocation_facts(path, key, revocations, initialize=True)

    async def adopt_restored(
        self, *, expected_revision: int, source_digest: str,
    ) -> StorageGenerationState:
        """登记带匹配验证回执的 unpublished 候选；不还原数据或创建恢复回执。"""
        current = await self._require(expected_revision)
        if current.phase is not StoragePhase.EMPTY:
            raise StorageGenerationOperationError("postgres_generation_not_empty")
        binding = await self._collect(
            "restored", "sha256:" + source_digest.removeprefix("sha256:"), state="unpublished",
        )
        await self._validate_candidate(binding)
        return await self._save(current, phase=StoragePhase.PREPARED, prepared=binding)

    async def _collect(
        self, source: Literal["empty", "restored"], source_digest: str | None,
        *, state: Literal["unpublished", "ready"],
    ) -> GenerationBinding:
        try:
            return await collect_generation_binding(
                self.database, deployment_kind=self.deployment_kind, bundles=self.bundles,
                source=source, source_digest=source_digest, state=state,
            )
        except ValueError as error:
            raise StorageGenerationOperationError(str(error)) from error

    async def _validate_candidate(self, binding: GenerationBinding) -> None:
        """复用恢复回执判定，并在治理重放前读取候选的当前持久格式。"""
        try:
            async with self.database.transaction(read_only=True) as connection:
                if binding.source == "restored":
                    await require_restore_evidence(connection, binding)
                await validate_current_records(connection, self.deployment_kind)
        except ValueError as error:
            raise StorageGenerationOperationError(str(error)) from error

    async def promote_prepared(self, *, expected_revision: int) -> StorageGenerationState:
        """先持久登记发布中，再在最新治理锁内撤销凭据并开放本候选；未知提交独立对账。"""
        current = await self._require(expected_revision)
        if current.phase not in {StoragePhase.PREPARED, StoragePhase.PUBLISHING} or current.prepared is None:
            raise StorageGenerationOperationError("postgres_generation_not_prepared")
        binding = current.prepared
        binding_digest = hashlib.sha256(canonical_storage_generation_json_bytes(binding.model_dump())).hexdigest()
        if current.phase is StoragePhase.PUBLISHING:
            async with self.database.transaction(read_only=True) as connection:
                row = await connection.fetch_one("SELECT state FROM app_ops.database_identity WHERE singleton=1")
                committed = await connection.fetch_one(
                    "SELECT binding_digest FROM app_ops.publication_runs WHERE publication_ref=%s",
                    (_publication_ref(binding_digest, current.revision),),
                )
            if row is not None and row["state"] == "ready":
                if committed is None or committed["binding_digest"] != binding_digest:
                    raise StorageGenerationOperationError("postgres_generation_publish_receipt_missing")
                observed = await self._collect(binding.source, binding.source_digest, state="ready")
                if observed != binding:
                    raise StorageGenerationOperationError("postgres_generation_publish_binding_changed")
                # 已发布候选复核原发布回执和绑定，不再次撤销其后建立的新会话。
                return await self._save(current, phase=StoragePhase.ACTIVE, active=binding, prepared=None)
        observed = await self._collect(binding.source, binding.source_digest, state="unpublished")
        if observed != binding:
            raise StorageGenerationOperationError("postgres_generation_prepared_binding_changed")
        await self._validate_candidate(binding)
        if current.phase is StoragePhase.PREPARED:
            current = await self._save(current, phase=StoragePhase.PUBLISHING)
        async with recovery_governance_checkpoint(
            self.database, ledger_path=self.governance.deletion_ledger, key_file=self.governance.key_file,
            revocation_path=self.governance.revocation_ledger, runner=self.runner,
            replay_additional_deletions=replay_ocr_records,
        ) as governance_receipt:
            await self._collect(binding.source, binding.source_digest, state="unpublished")
            async with self.database.transaction() as connection:
                identity = await connection.fetch_one(
                    "SELECT state FROM app_ops.database_identity WHERE singleton=1 FOR UPDATE"
                )
                if identity is None or identity["state"] != "unpublished":
                    raise StorageGenerationOperationError("postgres_generation_publication_race")
                await sanitize_workbench_restore_in_transaction(connection, now=datetime.now(UTC))
            await self._verify_restored_uploads()
            async with self.database.transaction() as connection:
                identity = await connection.fetch_one(
                    "SELECT state FROM app_ops.database_identity WHERE singleton=1 FOR UPDATE"
                )
                if identity is None or identity["state"] != "unpublished":
                    raise StorageGenerationOperationError("postgres_generation_publication_race")
                await validate_current_records(connection, self.deployment_kind)
                await connection.execute(
                    "INSERT INTO app_ops.publication_runs VALUES(%s,%s,%s,%s)",
                    (_publication_ref(binding_digest, current.revision), binding_digest,
                     utc_microseconds(datetime.now(UTC)),
                     canonical_storage_generation_json_bytes(asdict(governance_receipt))),
                )
                await connection.execute("UPDATE app_ops.database_identity SET state='ready' WHERE singleton=1")
            return await self._save(current, phase=StoragePhase.ACTIVE, active=binding, prepared=None)

    async def _verify_restored_uploads(self) -> None:
        """在发布事务之间完成上传清理与文件核验，成功后才开放候选。"""
        from business_workbench.storage_validation import prepare_restored_uploads
        from business_workbench.uploads import UploadStore

        async with PostgresDatabase(replace(self.database.profile, domain="wb_upload", max_size=1)) as database:
            store = UploadStore(self.upload_root, database)
            await prepare_restored_uploads(store, now=datetime.now(UTC))

    async def discard_prepared(self, *, expected_revision: int) -> StorageGenerationState:
        """解除未发布候选登记；不删除数据库、来源副本或治理事实。物理清理由资源清单独立执行。"""
        current = await self._require(expected_revision)
        if current.phase is not StoragePhase.PREPARED or current.prepared is None:
            raise StorageGenerationOperationError("postgres_generation_discard_forbidden")
        binding = current.prepared
        if await self._collect(binding.source, binding.source_digest, state="unpublished") != binding:
            raise StorageGenerationOperationError("postgres_generation_prepared_binding_changed")
        return await self._save(current, phase=StoragePhase.EMPTY, prepared=None)


def _publication_ref(binding_digest: str, revision: int) -> str:
    return hashlib.sha256(f"{binding_digest}:{revision}".encode("ascii")).hexdigest()
