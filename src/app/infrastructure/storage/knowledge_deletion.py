"""应用撤权维护：外部事实先持久化、短事务清除投影，再独立证明关系和在线WAL退休。"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.application.conversation.knowledge_external_inventory import ApplicationExternalDeletionObservationV1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.app_schema import POSTGRES_SCHEMA_FINGERPRINT, POSTGRES_SCHEMA_VERSION
from app.infrastructure.async_io import BlockingIoRunnerPort, blocking_io_resource
from app.infrastructure.conversation_store.knowledge_maintenance import (
    apply_application_knowledge_revocation,
    observe_application_knowledge_revocation,
)
from app.infrastructure.knowledge_clock import sample_knowledge_clock
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.storage.postgres_erasure import PostgresPhysicalErasure, digest_records
from app.infrastructure.storage.recovery.revocation_ledger import revocation_checkpoint
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path


@dataclass(frozen=True, slots=True)
class ApplicationMaintenanceStorageV1:
    """宿主清单显式绑定锁与状态卷；数据库身份由独立PostgreSQL配置和实际连接验证。"""

    operation_lock_path: Path
    state_root: Path
    uid: int
    gid: int
    state_file_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """只核路径表示和身份声明；实际文件与父链在维护租约内验证。"""
        if (type(self.uid) is not int or self.uid < 0 or type(self.gid) is not int or self.gid < 1
                or any(not path.is_absolute() or path.anchor == "//"
                       or normalize_absolute_path(path, field_name="application_maintenance_path") != path
                       for path in (self.operation_lock_path, self.state_root))
                or len(set(self.state_file_names)) != len(self.state_file_names)
                or any(not name or Path(name).name != name or name in {".", ".."}
                       for name in self.state_file_names)):
            raise KnowledgeContractError("application_maintenance_storage_invalid")


class PostgresApplicationKnowledgeMaintenance:
    """维护身份及PGDATA只存在于宿主代理，受限工作器只能提交原已领取治理义务。"""

    def __init__(
        self, database: PostgresDatabase, *, external_observation: ApplicationExternalDeletionObservationV1,
        storage: ApplicationMaintenanceStorageV1, physical: PostgresPhysicalErasure,
        revocation_ledger: Path, key_file: Path, runner: BlockingIoRunnerPort,
        clock: Callable[[], tuple[datetime, int]] = sample_knowledge_clock,
    ) -> None:
        if database.profile.domain != "app_core" or database.profile.purpose != "maintenance":
            raise KnowledgeContractError("application_maintenance_postgres_role_invalid")
        if (physical.database is not database
                or type(external_observation) is not ApplicationExternalDeletionObservationV1):
            raise KnowledgeContractError("application_maintenance_binding_invalid")
        self._database, self._external, self._storage = database, external_observation, storage
        self._physical, self._ledger, self._key, self._runner, self._clock = (
            physical, revocation_ledger, key_file, runner, clock,
        )

    async def execute(
        self, binding: ApplicationKnowledgeDeletionBindingV1, *, due_at: datetime,
    ) -> ApplicationPostgresDeletionResultV1:
        """先持久化外部撤权事实，再清除投影并完成关系重写与在线 WAL 退休。

        参数:
            binding（ApplicationKnowledgeDeletionBindingV1）限定已领取义务、撤权范围和清理修订。
            due_at（datetime）限定 UTC 完成截止时间；逻辑清理与物理核验共用剩余预算。

        返回:
            ApplicationPostgresDeletionResultV1: 独立回读逻辑记录、物理清退和外部状态后的脱敏证明。

        异常:
            KnowledgeContractError: 身份、治理事实、外部状态、截止时间或清退证据无法闭合时抛出。
        """
        return await self._run(binding, due_at=due_at, producer=None)

    async def observe(
        self, binding: ApplicationKnowledgeDeletionBindingV1, *, due_at: datetime,
        result: ApplicationPostgresDeletionResultV1,
    ) -> ApplicationPostgresDeletionResultV1:
        """重新核验既有清退证明及当前外部事实，不重新执行逻辑删除或物理重写。

        参数:
            binding（ApplicationKnowledgeDeletionBindingV1）限定必须与原证明一致的义务和清理修订。
            due_at（datetime）限定 UTC 观察截止时间；核验和独立回读共用剩余预算。
            result（ApplicationPostgresDeletionResultV1）提供生产者证明，用于逐项比对稳定身份和清退摘要。

        返回:
            ApplicationPostgresDeletionResultV1: 当前观察时刻的证明；稳定字段必须与生产者证明一致。

        异常:
            KnowledgeContractError: 原证明失配、外部撤权事实缺失、物理证据漂移或观察超时时抛出。
        """
        result.verify_for(binding, due_at)
        return await self._run(binding, due_at=due_at, producer=result)

    async def _run(
        self, binding: ApplicationKnowledgeDeletionBindingV1, *, due_at: datetime,
        producer: ApplicationPostgresDeletionResultV1 | None,
    ) -> ApplicationPostgresDeletionResultV1:
        started_at, started_boot = self._clock()
        if due_at.utcoffset() != timedelta(0) or not binding.effective_at <= started_at < due_at:
            raise KnowledgeContractError("application_deletion_deadline_invalid")
        budget = min(300.0, (due_at - started_at).total_seconds())
        deadline = time.monotonic() + budget

        def require_time() -> datetime:
            now, boot = self._clock()
            if (not started_at <= now < due_at or not started_boot <= boot < started_boot + int(budget * 1e9)
                    or time.monotonic() >= deadline):
                raise KnowledgeContractError("application_deletion_deadline_exhausted")
            return now

        @contextmanager
        def host_lease() -> Iterator[None]:
            with hold_bound_operation_lock(
                self._storage.operation_lock_path, mode=OperationLockMode.SHARED_RUNTIME,
                owner_gid=self._storage.gid, expected_effective_uid=self._storage.uid,
            ):
                self._verify_external_state(binding, started_at)
                yield

        async with blocking_io_resource(host_lease(), self._runner):
            await self._database.validate_schema(
                domain="app_core", version=POSTGRES_SCHEMA_VERSION, fingerprint=POSTGRES_SCHEMA_FINGERPRINT,
            )
            profile = self._database.profile
            async with revocation_checkpoint(
                self._ledger, self._key, database_id=profile.database_id,
                storage_generation=profile.storage_generation, runner=self._runner,
            ) as checkpoint:
                if producer is None:
                    await checkpoint.record(binding)
                    async with self._database.transaction(deadline=deadline) as transaction:
                        await apply_application_knowledge_revocation(transaction, binding, observed_at=require_time())
                        await transaction.execute(
                            "INSERT INTO app_ops.governance_receipts(kind,revision,record_digest,observed_at_us) "
                            "VALUES('knowledge_revocation',%s,%s,%s) ON CONFLICT(kind) DO UPDATE SET "
                            "revision=EXCLUDED.revision,record_digest=EXCLUDED.record_digest,"
                            "observed_at_us=EXCLUDED.observed_at_us",
                            (checkpoint.facts.revision, checkpoint.facts.digest, utc_microseconds(require_time())),
                        )
                    physical = await self._physical.execute(
                        binding.governance_operation_ref, binding.effect_revision, deadline=deadline,
                    )
                else:
                    if binding not in checkpoint.facts.entries:
                        raise KnowledgeContractError("application_deletion_external_fact_missing")
                    physical = await self._physical.observe(
                        binding.governance_operation_ref, binding.effect_revision, deadline=deadline,
                    )
                require_time()
                async with self._database.transaction(deadline=deadline, read_only=True) as transaction:
                    inventory = await observe_application_knowledge_revocation(transaction, binding)
                result = ApplicationPostgresDeletionResultV1.from_observation({
                    "deletion_obligation_ref": binding.obligation_ref,
                    "application_database_identity_digest": physical["database_identity_digest"],
                    "cleanup_revision": binding.effect_revision,
                    "logical_record_inventory_digest": digest_records(inventory),
                    "relation_rewrite_inventory_digest": physical["relation_inventory_digest"],
                    "physical_inventory_digest": physical["physical_inventory_digest"],
                    "wal_retired_through": physical["wal_retired_through"],
                    "external_record_inventory_digest": digest_records(self._external.stable_inventory()),
                    "new_backup_safe_after": require_time(), "completed_at": require_time(),
                })
            result.verify_for(binding, due_at)
            if producer is not None:
                stable_fields = (
                    "application_database_identity_digest", "cleanup_revision", "logical_record_inventory_digest",
                    "relation_rewrite_inventory_digest", "physical_inventory_digest", "wal_retired_through",
                    "external_record_inventory_digest",
                )
                if any(getattr(result, name) != getattr(producer, name) for name in stable_fields):
                    raise KnowledgeContractError("application_deletion_observer_identity_mismatch")
            return result

    def _verify_external_state(self, binding: ApplicationKnowledgeDeletionBindingV1, started_at: datetime) -> None:
        info = verify_application_state_files(self._storage)
        self._external.verify_for(
            binding, storage_generation=self._database.profile.storage_generation,
            volume_device=info.st_dev, volume_inode=info.st_ino,
            host_boot_id=Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
            started_at=started_at,
        )


def verify_application_state_files(storage: ApplicationMaintenanceStorageV1) -> os.stat_result:
    """独立枚举状态卷闭集；数据库在 PGDATA，状态卷不得保留未登记正文或导出。"""
    root = storage.state_root
    if has_redirect_path_component(root):
        raise KnowledgeContractError("application_external_volume_redirected")
    info = root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or set(os.listdir(root)) != set(storage.state_file_names):
        raise KnowledgeContractError("application_external_volume_records_present")
    for name in storage.state_file_names:
        value = (root / name).stat(follow_symlinks=False)
        if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or stat.S_IMODE(value.st_mode) != 0o600:
            raise KnowledgeContractError("application_external_volume_record_invalid")
    return info
