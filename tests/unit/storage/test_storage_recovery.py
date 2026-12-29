"""外部治理账本的密码学/原子文件合同及真实PostgreSQL恢复失败关闭。"""

from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO, Literal, cast

import pytest

from app.application.conversation.contracts import StoredConversation
from app.filesystem.atomic_publish import (
    AtomicFilePublishCollisionError,
    AtomicFilePublishError,
    publish_file_no_replace,
)
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.storage.errors import StorageBackupConfigurationError, StorageBackupIntegrityError
from app.infrastructure.storage.recovery import files as recovery_files
from app.infrastructure.storage.recovery import (
    instance_tombstone_ledger_path,
    load_deletion_tombstones,
    tombstone_ledger,
)
from app.infrastructure.storage.recovery.contracts import DeletionTombstone, StorageLineage, TombstoneLedgerData
from app.infrastructure.storage.recovery.journal import ConversationTombstoneJournal
from app.infrastructure.storage.recovery.postgres_governance import recovery_governance_checkpoint
from app.infrastructure.storage.recovery.revocation_ledger import RevocationFacts, write_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import (
    exclusive_tombstone_ledger_update,
    read_tombstone_ledger,
    write_tombstone_ledger,
)
from tests.business_audit_test_support import (
    WorkbenchConversationOwner,
    build_test_creation_audit,
    build_test_deletion_audit,
)

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")
_OWNER_OLD = WorkbenchConversationOwner("principal_recovery_old")
_OWNER_NEW = WorkbenchConversationOwner("principal_recovery_new")
_BINDING: StorageLineage = {"database_id": "database", "storage_generation": "generation"}


def _directory_identity(monkeypatch: pytest.MonkeyPatch, directory: Path, *, uid: int, gid: int) -> None:
    """只注入指定目录的身份观测；路径、类型、文件标识和真实文件操作保持不变。"""
    original_stat = Path.stat

    def directory_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        metadata = original_stat(path, follow_symlinks=follow_symlinks)
        if path != directory:
            return metadata
        values = list(metadata)
        values[4:6] = uid, gid
        return os.stat_result(values, {
            name: getattr(metadata, name) for name in dir(metadata) if name.startswith("st_")
        })

    monkeypatch.setattr(Path, "stat", directory_stat)


@pytest.mark.parametrize(
    ("current_uid", "expected_owner_uid", "accepted"),
    [(21, None, True), (0, None, False), (0, 21, True), (0, 22, False),
     (21, 21, True), (21, 22, False), (22, 21, False)],
)
def test_private_directory_owner_requires_explicit_root_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    current_uid: int, expected_owner_uid: int | None, accepted: bool,
) -> None:
    """当前身份可默认访问；仅 root 能显式访问登记属主，错误声明始终拒绝。"""
    _directory_identity(monkeypatch, tmp_path, uid=21, gid=42)
    permission_updates: list[int] = []

    def chmod_directory(path: Path, mode: int) -> None:
        assert path == tmp_path
        permission_updates.append(mode)
        os.chmod(path, mode)

    monkeypatch.setattr(recovery_files, "os", SimpleNamespace(**(vars(os) | {
        "getuid": lambda: current_uid, "chmod": chmod_directory,
    })))
    if accepted:
        assert recovery_files.ensure_private_directory(tmp_path, expected_owner_uid=expected_owner_uid) == tmp_path
    else:
        with pytest.raises(StorageBackupConfigurationError):
            recovery_files.ensure_private_directory(tmp_path, expected_owner_uid=expected_owner_uid)
    assert not tuple(tmp_path.iterdir())
    assert permission_updates == ([0o700] if accepted else [])


@pytest.mark.parametrize("ownership_denied", [False, True])
def test_ledger_publication_assigns_directory_identity_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownership_denied: bool,
) -> None:
    """委托属主在写入前交给 fchown；拒绝时回收临时文件，成功后真实加密账本可原子更新。"""
    _directory_identity(monkeypatch, tmp_path, uid=21, gid=42)
    acting_uid = 0
    monkeypatch.setattr(recovery_files, "os", SimpleNamespace(**(vars(os) | {"getuid": lambda: acting_uid})))
    ledger = tmp_path / "deletions.aesgcm"
    now = datetime.now(UTC)
    data = TombstoneLedgerData(now, now, (), **_BINDING)
    key = b"k" * 32
    assignments: list[tuple[int, int]] = []
    outputs: list[BinaryIO] = []

    def open_output(descriptor: int, mode: Literal["wb"]) -> BinaryIO:
        output = os.fdopen(descriptor, mode)
        outputs.append(output)
        return output

    def assign_owner(descriptor: int, uid: int, gid: int) -> None:
        assert outputs[-1].fileno() == descriptor and outputs[-1].tell() == 0
        assert os.fstat(descriptor).st_size == 0 and not ledger.exists()
        assignments.append((uid, gid))
        if ownership_denied:
            raise PermissionError("ownership transfer denied")

    monkeypatch.setattr(tombstone_ledger, "os", SimpleNamespace(**(vars(os) | {
        "getuid": lambda: acting_uid, "fchown": assign_owner, "fdopen": open_output,
    })))
    if ownership_denied:
        with pytest.raises(PermissionError, match="ownership transfer denied"):
            write_tombstone_ledger(ledger, key, data, replace_existing=False, expected_owner_uid=21)
        assert not tuple(tmp_path.iterdir())
    else:
        write_tombstone_ledger(ledger, key, data, replace_existing=False, expected_owner_uid=21)
        acting_uid = 21
        updated = replace(data, updated_at=now + timedelta(seconds=1))
        with exclusive_tombstone_ledger_update(ledger) as actual:
            assert read_tombstone_ledger(actual, key, **_BINDING) == data
            write_tombstone_ledger(actual, key, updated, replace_existing=True)
        assert read_tombstone_ledger(ledger, key, **_BINDING) == updated
        assert tuple(tmp_path.iterdir()) == (ledger,)
    assert assignments == [(21, 42)]


def test_tombstone_ledger_binds_lineage_and_allows_instance_relocation(tmp_path: Path) -> None:
    """同谱系可移到新实例；异谱系拒读，非法身份不能覆盖账本，摘要绑定实际发布明文。"""
    key = b"k" * 32
    now = datetime(2026, 7, 1, tzinfo=UTC)
    data = TombstoneLedgerData(now, now, (), **_BINDING)
    source = instance_tombstone_ledger_path(tmp_path / "source_instance")
    write_tombstone_ledger(source, key, data, replace_existing=False)
    raw = source.read_bytes()
    restored = instance_tombstone_ledger_path(tmp_path / "restored_instance")
    restored.parent.mkdir(parents=True, mode=0o700)
    restored.write_bytes(raw)
    restored.chmod(0o600)
    assert read_tombstone_ledger(restored, key, **_BINDING) == data
    digest = tombstone_ledger.deletion_ledger_digest(data)
    header = tombstone_ledger._LEDGER_HEADER.unpack_from(raw)
    assert digest == "sha256:" + header[-1].hex()
    fields: tuple[Literal["database_id", "storage_generation"], ...] = ("database_id", "storage_generation")
    for field in fields:
        foreign = _BINDING.copy()
        foreign[field] = "foreign"
        with pytest.raises(StorageBackupIntegrityError, match="谱系"):
            read_tombstone_ledger(restored, key, **foreign)
        assert tombstone_ledger.deletion_ledger_digest(replace(data, **foreign)) != digest
        invalid = _BINDING.copy()
        invalid[field] = "../invalid"
        with pytest.raises(StorageBackupConfigurationError, match="谱系"):
            read_tombstone_ledger(restored, key, **invalid)
        with pytest.raises(StorageBackupConfigurationError, match="谱系"):
            write_tombstone_ledger(restored, key, replace(data, **invalid), replace_existing=True)
        assert restored.read_bytes() == raw
    with pytest.raises(StorageBackupConfigurationError, match="密钥必须是 32 字节"):
        read_tombstone_ledger(restored, b"k" * 16, **_BINDING)


def _write_key(path: Path, value: bytes = b"r" * 32) -> None:
    """写入测试专用 32 字节密钥并收紧 POSIX 权限。

    参数:
        path（Path）表示 pytest 临时目录内的密钥文件。
        value（bytes）表示恰好 32 字节的合成密钥，不含真实凭据。
    """

    path.write_bytes(value)
    path.chmod(0o600)


def _conversation(conversation_id: str, owner: str = _OWNER_OLD) -> StoredConversation:
    """构造固定时间的最小持久化会话。

    参数:
        conversation_id（str）表示测试会话安全引用。
        owner（str）表示该会话的服务端授权空间引用。

    返回:
        StoredConversation: 不含消息或事件的有效会话对象。
    """

    created_at = datetime(2026, 7, 1, tzinfo=UTC)
    return StoredConversation(
        conversation_id=conversation_id,
        authorization_space_ref=owner,
        context_snapshot_ref=f"context_{conversation_id}",
        context_snapshot_hash=f"hash_{conversation_id}",
        audit_ref=f"audit_{hashlib.sha256(owner.encode()).hexdigest()[:8]}_{conversation_id}",
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.mark.parametrize(
    ("ledger_data", "error_pattern"),
    (
        (
            TombstoneLedgerData(
                datetime.min.replace(tzinfo=UTC),
                datetime.max.replace(tzinfo=UTC),
                (DeletionTombstone("conversation_missing_time", _OWNER_OLD, cast(datetime, None)),),
                **_BINDING,
            ),
            "时间必须是 datetime",
        ),
        (
            TombstoneLedgerData(
                datetime(2026, 7, 2, tzinfo=UTC),
                datetime(2026, 7, 1, tzinfo=UTC),
                (),
                **_BINDING,
            ),
            "更新时间不得早于创建时间",
        ),
        (
            TombstoneLedgerData(
                datetime(2026, 7, 1, tzinfo=UTC),
                datetime(2026, 7, 2, tzinfo=UTC),
                (
                    DeletionTombstone(
                        "conversation_duplicate",
                        _OWNER_OLD,
                        datetime(2026, 7, 2, tzinfo=UTC),
                    ),
                    DeletionTombstone(
                        "conversation_duplicate",
                        _OWNER_OLD,
                        datetime(2026, 7, 2, tzinfo=UTC),
                    ),
                ),
                **_BINDING,
            ),
            "记录必须唯一并按稳定键排序",
        ),
        (
            TombstoneLedgerData(
                datetime(2026, 7, 1, tzinfo=UTC),
                datetime(2026, 7, 2, tzinfo=UTC),
                (
                    DeletionTombstone(
                        "conversation_z",
                        _OWNER_OLD,
                        datetime(2026, 7, 2, tzinfo=UTC),
                    ),
                    DeletionTombstone(
                        "conversation_a",
                        _OWNER_OLD,
                        datetime(2026, 7, 2, tzinfo=UTC),
                    ),
                ),
                **_BINDING,
            ),
            "记录必须唯一并按稳定键排序",
        ),
        (
            TombstoneLedgerData(
                datetime(2026, 7, 1, tzinfo=UTC),
                datetime(2026, 7, 2, tzinfo=UTC),
                (
                    DeletionTombstone(
                        "conversation_future",
                        _OWNER_OLD,
                        datetime(2026, 7, 3, tzinfo=UTC),
                    ),
                ),
                **_BINDING,
            ),
            "删除墓碑时间不得晚于账本更新时间",
        ),
    ),
)
def test_tombstone_writer_rejects_models_that_its_reader_would_reject(
    tmp_path: Path,
    ledger_data: TombstoneLedgerData,
    error_pattern: str,
) -> None:
    """写入器必须在产生临时文件前拒绝读回时不可能成立的时间、唯一性和排序状态。

    参数:
        tmp_path（Path）表示隔离墓碑账本目标的 pytest 临时目录。
        ledger_data（TombstoneLedgerData）表示一项违反读取合同的内存模型。
        error_pattern（str）表示该不变量对应的稳定失败类别。
    """

    ledger_path = tmp_path / "invalid-ledger.aesgcm"

    with pytest.raises(StorageBackupConfigurationError, match=error_pattern):
        write_tombstone_ledger(
            ledger_path,
            b"k" * 32,
            ledger_data,
            replace_existing=False,
        )

    assert not ledger_path.exists()


def test_tombstone_writer_rejects_non_aes256_key_before_creating_files(
    tmp_path: Path,
) -> None:
    """账本写入器必须在创建目录或临时文件前拒绝不是 32 字节的密钥。

    参数:
        tmp_path（Path）表示隔离墓碑账本目标的 pytest 临时目录。
    """

    ledger_path = tmp_path / "invalid-key" / "ledger.aesgcm"
    now = datetime(2026, 7, 1, tzinfo=UTC)

    with pytest.raises(StorageBackupConfigurationError, match="密钥必须是 32 字节"):
        write_tombstone_ledger(
            ledger_path,
            b"short",
            TombstoneLedgerData(now, now, (), **_BINDING),
            replace_existing=False,
        )

    assert not ledger_path.parent.exists()


@pytest.mark.parametrize(("error_type", "error_pattern"), (
    (AtomicFilePublishCollisionError, "初始化发生并发碰撞"),
    (AtomicFilePublishError, "初始化发布失败"),
))
def test_tombstone_initial_publish_failure_preserves_competing_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[AtomicFilePublishError],
    error_pattern: str,
) -> None:
    """禁止覆盖发布区分碰撞和一般失败，只清理本轮临时文件并保留竞争者内容。

    参数:
        tmp_path（Path）表示隔离竞争目标和本轮临时账本的 pytest 目录。
        monkeypatch（pytest.MonkeyPatch）表示在原子发布动作内建立竞争者目标。
        error_type（type[AtomicFilePublishError]）表示发布原语交付的失败类别。
        error_pattern（str）表示墓碑写入器对该类别的诊断。
    """

    ledger_path = tmp_path / "ledger.aesgcm"
    competing_content = b"competing-ledger"
    now = datetime(2026, 7, 1, tzinfo=UTC)

    def fail_during_publish(_partial: Path, target: Path) -> None:
        """目标已由其他写者占用，发布原语交付原始失败类别。"""

        target.write_bytes(competing_content)
        raise error_type("synthetic tombstone publish failure")

    monkeypatch.setattr(
        "app.infrastructure.storage.recovery.tombstone_ledger.publish_file_no_replace",
        fail_during_publish,
    )

    with pytest.raises(StorageBackupConfigurationError, match=error_pattern):
        write_tombstone_ledger(
            ledger_path,
            b"k" * 32,
            TombstoneLedgerData(now, now, (), **_BINDING),
            replace_existing=False,
        )

    assert ledger_path.read_bytes() == competing_content
    assert not tuple(tmp_path.glob("*.partial"))


def test_tombstone_replacement_fsync_failure_preserves_replacement_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """替换发布后的目录同步失败不得按首次初始化所有权删除最终 ledger。

    参数:
        tmp_path（Path）表示隔离既有账本和替换临时文件的 pytest 目录。
        monkeypatch（pytest.MonkeyPatch）表示在替换完成后注入目录同步故障。
    """

    ledger_path = tmp_path / "ledger.aesgcm"
    key = b"k" * 32
    created_at = datetime(2026, 7, 1, tzinfo=UTC)
    write_tombstone_ledger(
        ledger_path,
        key,
        TombstoneLedgerData(created_at, created_at, (), **_BINDING),
        replace_existing=False,
    )
    updated_at = datetime(2026, 7, 2, tzinfo=UTC)
    replacement = TombstoneLedgerData(
        created_at,
        updated_at,
        (DeletionTombstone("conversation_replaced", _OWNER_OLD, updated_at),),
        **_BINDING,
    )

    def fail_directory_fsync(_directory: Path) -> None:
        """在替换最终名称后模拟目录持久化失败。"""

        raise OSError("synthetic tombstone replacement fsync failure")

    monkeypatch.setattr(
        "app.infrastructure.storage.recovery.tombstone_ledger.fsync_directory",
        fail_directory_fsync,
    )

    with pytest.raises(OSError, match="tombstone replacement fsync failure"):
        write_tombstone_ledger(
            ledger_path,
            key,
            replacement,
            replace_existing=True,
        )

    assert read_tombstone_ledger(ledger_path, key, **_BINDING) == replacement
    assert not tuple(tmp_path.glob("*.partial"))


def test_tombstone_update_lock_reconciles_interrupted_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定锁名已发布后到达的控制流不得伪造崩溃遗留锁。"""

    ledger = instance_tombstone_ledger_path(tmp_path.resolve())
    interruption = KeyboardInterrupt("injected lock publish interruption")

    def _publish_then_interrupt(partial: Path, target: Path) -> None:
        """完成真实禁止覆盖发布后注入控制流。"""

        publish_file_no_replace(partial, target)
        raise interruption

    monkeypatch.setattr(
        "app.infrastructure.storage.recovery.tombstone_ledger.publish_file_no_replace",
        _publish_then_interrupt,
    )

    with (
        pytest.raises(KeyboardInterrupt) as captured,
        exclusive_tombstone_ledger_update(ledger),
    ):
        raise AssertionError("锁发布中断后不得进入受保护区")

    assert captured.value is interruption
    lock_path = ledger.parent / f".{ledger.name}.update.lock"
    assert not lock_path.exists()
    monkeypatch.setattr(
        "app.infrastructure.storage.recovery.tombstone_ledger.publish_file_no_replace",
        publish_file_no_replace,
    )
    with exclusive_tombstone_ledger_update(ledger):
        assert lock_path.exists()
    assert not lock_path.exists()


@pytest.mark.integration
def test_replay_preserves_deletion_and_owner_boundary_under_latest_ledger_lock(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """真实恢复只重放相同owner的删除；双账本锁保持到调用方完成候选检查，绝不自动ready。"""
    runtime, admin, maintenance = (postgres_test_databases[key] for key in ("app_core", "admin", "core_maintenance"))
    ledger, revoked, key = tmp_path / "deletions", tmp_path / "revocations", tmp_path / "key"
    _write_key(key)
    created, deleted = datetime(2026, 7, 1, tzinfo=UTC), datetime(2026, 7, 2, tzinfo=UTC)
    write_tombstone_ledger(
        ledger,
        b"r" * 32,
        TombstoneLedgerData(created, deleted, (DeletionTombstone("conversation_recovery", _OWNER_OLD, deleted),),
            database_id=runtime.profile.database_id, storage_generation=runtime.profile.storage_generation),
        replace_existing=False,
    )
    write_revocation_facts(
        revoked,
        b"r" * 32,
        RevocationFacts(runtime.profile.database_id, runtime.profile.storage_generation, 0, ()),
        initialize=True,
    )

    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        for database in (runtime, admin, maintenance):
            await database.astart()
        try:
            store = PostgresConversationStore(runtime, storage_generation=runtime.profile.storage_generation)
            await store.astart()
            for owner in (_OWNER_OLD, _OWNER_NEW):
                conversation = _conversation("conversation_recovery", owner)
                await store.add_conversation(conversation, build_test_creation_audit(conversation))
            async with admin.transaction() as connection:
                await connection.execute("UPDATE app_ops.database_identity SET state='unpublished'")
            async with recovery_governance_checkpoint(
                maintenance, ledger_path=ledger, key_file=key, revocation_path=revoked, runner=runner
            ) as receipt:
                assert receipt.replayed_deletions == 1
                with pytest.raises(StorageBackupConfigurationError), exclusive_tombstone_ledger_update(ledger):
                    raise AssertionError("latest ledger lock released before publication")
                async with maintenance.transaction() as connection:
                    rows = await connection.fetch_all("SELECT authorization_space_ref,deleted_at FROM conversations")
                    state = await connection.fetch_one("SELECT state FROM app_ops.database_identity")
                by_owner = {row["authorization_space_ref"]: row["deleted_at"] for row in rows}
                assert by_owner[_OWNER_OLD] is not None and by_owner[_OWNER_NEW] is None
                assert state is not None and state["state"] == "unpublished"
            assert not (ledger.parent / ("." + ledger.name + ".update.lock")).exists()
        finally:
            for database in (maintenance, admin, runtime):
                await database.aclose()
            await runner.aclose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("failure", ["missing", "tampered", "wrong_key", "foreign_lineage"])
def test_current_ledger_failure_cannot_be_replaced_by_old_backup_copy(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    failure: str,
) -> None:
    """缺失、篡改、错误密钥或异谱系的当前账本保持候选未发布，不能降级成认证空账本。"""
    database, admin = postgres_test_databases["core_maintenance"], postgres_test_databases["admin"]
    ledger, revoked, key = tmp_path / "current-deletions", tmp_path / "current-revocations", tmp_path / "key"
    _write_key(key, b"x" * 32 if failure == "wrong_key" else b"r" * 32)
    now = datetime.now(UTC)
    if failure != "missing":
        write_tombstone_ledger(ledger, b"r" * 32, TombstoneLedgerData(
            now, now, (),
            database_id="foreign_database" if failure == "foreign_lineage" else database.profile.database_id,
            storage_generation=database.profile.storage_generation,
        ), replace_existing=False)
        if failure == "tampered":
            raw = bytearray(ledger.read_bytes())
            raw[-1] ^= 1
            ledger.write_bytes(raw)
    write_revocation_facts(
        revoked,
        b"r" * 32,
        RevocationFacts(database.profile.database_id, database.profile.storage_generation, 0, ()),
        initialize=True,
    )

    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        await admin.astart()
        await database.astart()
        try:
            async with admin.transaction() as connection:
                await connection.execute("UPDATE app_ops.database_identity SET state='unpublished'")
            with pytest.raises((StorageBackupIntegrityError, StorageBackupConfigurationError, OSError)):
                async with recovery_governance_checkpoint(
                    database, ledger_path=ledger, key_file=key, revocation_path=revoked, runner=runner
                ):
                    raise AssertionError("invalid current governance accepted")
            async with database.transaction() as connection:
                identity = await connection.fetch_one("SELECT state FROM app_ops.database_identity")
                assert identity is not None and identity["state"] == "unpublished"
        finally:
            await database.aclose()
            await admin.aclose()
            await runner.aclose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_journal_concurrency_and_clock_regression_preserve_authenticated_bytes(
    tmp_path: Path,
    postgres_core_database: PostgresDatabase,
) -> None:
    """已有锁拒绝第二写方；时间倒退不能覆盖当前账本，成功重试仍保留删除事实。"""
    database = postgres_core_database
    key, ledger = tmp_path / "key", tmp_path / "ledger"
    _write_key(key)
    now = datetime(2026, 7, 3, tzinfo=UTC)
    binding: StorageLineage = {
        "database_id": database.profile.database_id, "storage_generation": database.profile.storage_generation,
    }
    write_tombstone_ledger(ledger, b"r" * 32, TombstoneLedgerData(now, now, (), **binding), replace_existing=False)

    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        await database.astart()
        journal = ConversationTombstoneJournal(database, ledger, key, runner)
        try:
            async with database.transaction() as connection:
                await connection.execute(
                    "UPDATE app_core.storage_metadata SET metadata_value='1' "
                    "WHERE metadata_key='tombstone_ledger_initialized'"
                )
            before = ledger.read_bytes()
            with exclusive_tombstone_ledger_update(ledger), pytest.raises(StorageBackupConfigurationError):
                async with journal.checkpoint(now):
                    raise AssertionError("concurrent ledger writer admitted")
            with pytest.raises(StorageBackupConfigurationError):
                async with journal.checkpoint(now - timedelta(days=1)) as checkpoint:
                    await checkpoint.record_delete(_OWNER_OLD, "conversation_recovery", now - timedelta(days=1))
            assert ledger.read_bytes() == before
            async with journal.checkpoint(now) as checkpoint:
                await checkpoint.record_delete(_OWNER_OLD, "conversation_recovery", now)
            assert len(load_deletion_tombstones(ledger, key, **binding)) == 1
        finally:
            await database.aclose()
            await runner.aclose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_real_maintenance_records_permanent_tombstone_before_deleting_rows(
    tmp_path: Path,
    postgres_core_database: PostgresDatabase,
) -> None:
    """实际清理前写入永久外部事实，物理WAL清理保持独立pending义务，不假称普通DELETE已擦除。"""
    database = postgres_core_database
    key, ledger = tmp_path / "key", tmp_path / "ledger"
    _write_key(key)
    now = datetime(2026, 7, 1, tzinfo=UTC)
    binding: StorageLineage = {
        "database_id": database.profile.database_id, "storage_generation": database.profile.storage_generation,
    }
    write_tombstone_ledger(ledger, b"r" * 32, TombstoneLedgerData(now, now, (), **binding), replace_existing=False)

    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        await database.astart()
        journal = ConversationTombstoneJournal(database, ledger, key, runner)
        store = PostgresConversationStore(
            database, storage_generation=database.profile.storage_generation, deletion_journal=journal
        )
        try:
            await store.astart()
            async with database.transaction() as connection:
                await connection.execute(
                    "UPDATE app_core.storage_metadata SET metadata_value='1' "
                    "WHERE metadata_key='tombstone_ledger_initialized'"
                )
            conversation = _conversation("conversation_recovery")
            await store.add_conversation(conversation, build_test_creation_audit(conversation))
            deleted = datetime(2026, 7, 2, tzinfo=UTC)
            await store.mark_conversation_deleted(
                authorization_space_ref=_OWNER_OLD,
                conversation_id=conversation.conversation_id,
                deletion_audit=build_test_deletion_audit(
                    authorization_space_ref=_OWNER_OLD,
                    conversation_id=conversation.conversation_id,
                    trace_id="trace_recovery_purge",
                ),
                deleted_at=deleted,
            )
            report = await store.run_storage_maintenance(current_time=deleted + timedelta(days=8))
            assert report.purged_conversations == 1
            assert load_deletion_tombstones(ledger, key, **binding)[0].purged is True
            async with database.transaction() as connection:
                assert await connection.fetch_one("SELECT 1 FROM conversations") is None
                assert (
                    await connection.fetch_one("SELECT 1 FROM physical_erasure_obligations WHERE state='pending'")
                    is not None
                )
        finally:
            await database.aclose()
            await runner.aclose()

    asyncio.run(scenario())
