"""原生维护使用真实暂存事务和文件，验证原范围清除、独立回读及中断后的同一身份续接。"""

import asyncio
import hashlib
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.infrastructure.postgres import PostgresDatabase
from business_workbench import upload_files
from business_workbench.upload_contracts import new_reference
from business_workbench.upload_files import (
    UploadError,
)
from business_workbench.upload_maintenance import UploadLogicalCleanupInventory
from business_workbench.uploads import (
    UploadStore,
    initialize_missing_upload_store,
    maintain_uploads_v1,
    receive_content,
)
from knowledge_base.adapters.filesystem.import_inbox import ImportInboxFilesystemError, PosixImportInbox
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from lyraflock_server.import_publication import prepare_import_directory
from tests.postgres_resources import PostgresTestResource
from tests.unit.host_runtime.knowledge_base.governance._application_deletion_result_test_support import _binding
from tests.unit.lyraflock_server.installation_support import installation_for
from tests.workbench_postgres_test_support import create_upload_store
from tests.workbench_upload_test_support import _body, _request

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(sys.platform != "linux", reason="真实 Linux 文件所有者及权限"),
]


@pytest.fixture
def upload_maintenance_lock_as_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 root 行为测试仍实际持锁，并验证产品要求的 root 锁身份。"""
    if os.name != "posix" or os.geteuid() == 0:
        return
    from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
    from business_workbench import upload_maintenance

    @contextmanager
    def lock(
        path: Path, *, mode: OperationLockMode, owner_uid: int, owner_gid: int, expected_effective_uid: int,
    ) -> Iterator[None]:
        assert (mode, owner_uid, owner_gid, expected_effective_uid) == (
            OperationLockMode.EXCLUSIVE_MAINTENANCE, 0, 0, 0,
        )
        with hold_bound_operation_lock(
            path, mode=mode, owner_uid=os.geteuid(), owner_gid=os.getegid(), expected_effective_uid=os.geteuid(),
        ):
            yield

    monkeypatch.setattr(upload_maintenance, "hold_bound_operation_lock", lock)


@pytest.fixture
async def upload_maintenance_database(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> AsyncIterator[PostgresDatabase]:
    """宿主清理使用真实独立维护角色，不能冒用普通上传运行权限。"""
    async with postgres_test_databases["upload_maintenance"] as database:
        yield database


def _cleanup_lock(root: Path) -> Path:
    """测试单独创建 root 私有锁；生产只能读取已登记资源路径。"""
    path = root.parent / "upload-cleanup.lock"
    if not path.exists():
        path.write_bytes(b"")
        path.chmod(0o640)
    return path


@pytest.fixture
async def exclusive_upload_maintenance_database(
    postgres_exclusive_cluster_databases: dict[str, PostgresDatabase],
) -> AsyncIterator[PostgresDatabase]:
    """物理删除使用独占集群的维护身份，普通上传事务继续使用数据库级夹具。"""
    async with postgres_exclusive_cluster_databases["upload_maintenance"] as database:
        yield database


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
async def test_official_only_empty_upload_store_provides_real_deletion_inventory(
    tmp_path: Path, upload_maintenance_database: PostgresDatabase,
) -> None:
    """文件根不含数据库；空上传域通过 PostgreSQL 提供真实、只读的删除范围回读。"""
    data_root = tmp_path / "data"
    data_root.mkdir(mode=0o700)
    upload = data_root / "uploads"
    assert initialize_missing_upload_store(upload)
    owner = (os.geteuid(), os.getegid())
    assert (upload.stat().st_uid, upload.stat().st_gid, upload.stat().st_mode & 0o777) == (*owner, 0o700)
    assert not tuple(upload.iterdir())
    source = new_reference()
    binding = replace(
        _binding(), trigger_object_kind="source_lineage", trigger_object_ref=source,
        target_ref=source, change_object_kind="source", change_object_ref=source,
    )
    lock = _cleanup_lock(upload)
    with pytest.raises(ValueError, match="upload_maintenance_revision_missing"):
        await maintain_uploads_v1(
            upload, upload_maintenance_database, binding, owner=owner, observation_only=True, maintenance_lock=lock)
    cleaned = await maintain_uploads_v1(
        upload, upload_maintenance_database, binding, owner=owner, observation_only=False, maintenance_lock=lock)
    inventory = await maintain_uploads_v1(
        upload, upload_maintenance_database, binding, owner=owner, observation_only=True, maintenance_lock=lock)
    assert inventory.remaining_matches == 0 and inventory == cleaned
    original = upload.stat().st_ino
    assert not initialize_missing_upload_store(upload)
    assert upload.stat().st_ino == original and not tuple(upload.iterdir())
    async with upload_maintenance_database.transaction() as transaction:
        assert await transaction.fetch_one("SELECT COUNT(*) AS total FROM upload") == {"total": 0}

    invalid_root = data_root / "damaged-uploads"
    invalid_root.write_bytes(b"unreadable upload state")
    assert not initialize_missing_upload_store(invalid_root)
    with pytest.raises(ValueError):
        await maintain_uploads_v1(
            invalid_root, upload_maintenance_database, binding, owner=owner,
            observation_only=True, maintenance_lock=lock,
        )
    assert invalid_root.read_bytes() == b"unreadable upload state"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() != 0, reason="真实 root 导入发布及上传账本互斥")
@pytest.mark.requires_root
async def test_online_cleanup_serializes_publication_and_keeps_reconfirmed_package(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
) -> None:
    """复制期间持久租约阻止删除；释放后清理原副本，保留已重新确认权限的新包。"""
    store, binding, removed, _kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    item = ImmutableImportPackageV1.from_canonical_bytes((removed / "manifest.json").read_bytes()).objects[0]
    binding = replace(
        binding,
        trigger_object_kind="operation",
        trigger_object_ref=binding.governance_operation_ref,
        target_ref=binding.governance_operation_ref,
    )
    inbox = tmp_path / "inbox"
    inbox.mkdir(mode=0o750)
    with _private_files():
        view = await store.create(
            _request().model_copy(
                update={
                    "source_ref": item.source_ref,
                    "previous_source_version_ref": item.source_version_ref,
                    "relation_kind": "replaces",
                    "source_label": "reconfirmed",
                    "source_classification": "internal",
                }
            ),
            binding.space_ref,
            "internal-admin",
            audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
        )
        current = await receive_content(store, view.upload_ref, "internal-admin", _body())
        await store.confirm_access_revision(
            view.upload_ref,
            "internal-admin",
            expected_upload_revision=current.revision,
            access_revision=str(binding.effect_revision),
        )
        await _prepare(store, inbox, view.upload_ref)

    async def purge() -> None:
        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(os.geteuid(), os.getegid()),
            observation_only=False,
            maintain_copies=lambda preserved: PosixImportInbox(root=inbox).maintain_workbench_copies(
                space_ref=binding.space_ref,
                source_ref=item.source_ref,
                observation_only=False,
                preserved_package_refs=preserved,
            ),
            maintenance_lock=_cleanup_lock(store.root),
        )

    lease = await store.begin_publication(removed.name, "internal-admin")
    try:
        with pytest.raises(ValueError, match="target_publishing"):
            await purge()
        await prepare_import_directory(
            staging_root=store.root,
            inbox_root=inbox,
            upload_ref=removed.name,
            upload_owner_uid=0,
            import_group_gid=os.getegid(),
            manifest_bytes=lease.manifest_bytes,
            finalize=lambda: store.finalize_publication(lease),
        )
    finally:
        await store.release_publication(lease)
    await purge()
    assert not removed.exists() and not (inbox / removed.name).exists()
    assert (store.root / view.upload_ref).exists() and (inbox / view.upload_ref).exists()
    with pytest.raises(UploadError, match="upload_not_found"):
        await store.begin_publication(removed.name, "internal-admin")


@contextmanager
def _private_files() -> Iterator[None]:
    """与正式服务相同的私有 umask；不伪造实际进程 UID。"""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


async def _uploads(
    root: Path, database: PostgresDatabase
) -> tuple[UploadStore, ApplicationKnowledgeDeletionBindingV1, Path, Path]:
    """两个不同来源共用空间；仅测试接收与暂存，不宣称小载荷通过真实文档解析。"""
    with _private_files():
        now = datetime.now(UTC).timestamp()
        store = await create_upload_store(root, database, clock=lambda: now)
        space, sources = new_reference(), []
        for name in ("erase-this-source.pdf", "keep-this-source.pdf"):
            request = _request().model_copy(update={"filename": name})
            view = await store.create(
                request, space, "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
            )
            (await receive_content(store, view.upload_ref, "internal-admin", _body()))
            package = (await store.import_request(view.upload_ref, "internal-admin"))[1]
            (await store.mark_accepted(view.upload_ref, "internal-admin"))
            sources.append((view, package))
    first, last = sources
    source = first[1].objects[0].source_ref
    binding = replace(
        _binding(),
        space_ref=space,
        trigger_object_kind="source_lineage",
        trigger_object_ref=source,
        target_ref=source,
        change_object_kind="source",
        change_object_ref=source,
    )
    return store, binding, root / first[0].upload_ref, root / last[0].upload_ref


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
@pytest.mark.parametrize("scope_kind", ("source_lineage", "source", "material"))
async def test_native_upload_purge_preserves_sibling_and_requires_independent_absence(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
    scope_kind: str,
) -> None:
    """来源收紧清理全部上传版本，材料收紧只定位原版本；其他来源保留。"""
    store, binding, removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    owner = (os.geteuid(), os.getegid())
    item = ImmutableImportPackageV1.from_canonical_bytes((removed / "manifest.json").read_bytes()).objects[0]
    with _private_files():
        revision = await store.create(
            _request().model_copy(
                update={
                    "source_ref": item.source_ref,
                    "previous_source_version_ref": item.source_version_ref,
                    "relation_kind": "replaces",
                    "source_label": "同源修订",
                    "source_classification": "internal",
                }
            ),
            binding.space_ref,
            "internal-admin",
            audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
        )
        (await receive_content(store, revision.upload_ref, "internal-admin", _body()))
        (await store.import_request(revision.upload_ref, "internal-admin"))
        (await store.mark_accepted(revision.upload_ref, "internal-admin"))
    revised = store.root / revision.upload_ref
    version = item.source_version_ref if scope_kind == "material" else None
    if scope_kind != "source_lineage":
        binding = replace(
            binding,
            trigger_object_kind="operation",
            trigger_object_ref=binding.governance_operation_ref,
            target_ref=binding.governance_operation_ref,
            change_object_kind=scope_kind,
            change_object_ref=new_reference() if scope_kind == "material" else item.source_ref,
        )
    original = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in kept.iterdir()}
    with pytest.raises(ValueError, match="target_remaining"):
        (
            await maintain_uploads_v1(
                store.root,
                store.database,
                binding,
                owner=owner,
                material_source_version_ref=version,
                observation_only=True,
                maintenance_lock=_cleanup_lock(store.root),
            )
        )
    producer = await maintain_uploads_v1(
        store.root,
        store.database,
        binding,
        owner=owner,
        material_source_version_ref=version,
        observation_only=False,
        maintenance_lock=_cleanup_lock(store.root),
    )
    observer = await maintain_uploads_v1(
        store.root,
        store.database,
        binding,
        owner=owner,
        material_source_version_ref=version,
        observation_only=True,
        maintenance_lock=_cleanup_lock(store.root),
    )
    assert producer == observer
    assert not removed.exists()
    assert revised.exists() is (scope_kind == "material")
    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in kept.iterdir()} == original
    async with store.database.transaction() as tx:
        records = await tx.fetch_all("SELECT request_bytes FROM upload")
        assert all(b"erase-this-source.pdf" not in row["request_bytes"] for row in records)
    assert (
        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=owner,
            material_source_version_ref=version,
            observation_only=False,
            maintenance_lock=_cleanup_lock(store.root),
        )
    ).cleanup_revision == observer.cleanup_revision


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
async def test_native_upload_interruption_keeps_original_row_until_reconciled(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件删除后事务中断，独立观察仍拒绝；原行登记允许精确重试而不扩大删除范围。"""
    store, binding, removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    discard = upload_files.discard_upload_directory

    def interrupted(root: Path, upload_ref: str) -> None:
        """只在真实文件删除后注入 I/O 失败，数据库事务仍由原实现处理。"""
        discard(root, upload_ref)
        raise OSError("injected directory sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(upload_files, "discard_upload_directory", interrupted)
        with pytest.raises(OSError):
            (
                await maintain_uploads_v1(
                    store.root,
                    store.database,
                    binding,
                    owner=(os.geteuid(), os.getegid()),
                    observation_only=False,
                    maintenance_lock=_cleanup_lock(store.root),
                )
            )
    assert not removed.exists() and kept.exists()
    with pytest.raises(ValueError, match="target_remaining"):
        (
            await maintain_uploads_v1(
                store.root,
                store.database,
                binding,
                owner=(os.geteuid(), os.getegid()),
                observation_only=True,
                maintenance_lock=_cleanup_lock(store.root),
            )
        )
    (
        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(os.geteuid(), os.getegid()),
            observation_only=False,
            maintenance_lock=_cleanup_lock(store.root),
        )
    )


@pytest.mark.skipif(os.name != "posix" or os.geteuid() != 0, reason="真实 root 导入副本身份")
@pytest.mark.parametrize("scope_kind", ("source_lineage", "source_version"))
@pytest.mark.requires_root
async def test_native_inbox_purge_matches_sealed_source_and_upload_without_touching_sibling(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
    scope_kind: str,
) -> None:
    """root 封存原件按 package/source/version 精确清除，保留同空间其他来源。"""
    store, binding, removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    inbox_root = tmp_path / "inbox"
    inbox_root.mkdir(mode=0o750)
    inbox_root.chmod(0o750)
    for upload in (removed, kept):
        (await _prepare(store, inbox_root, upload.name))
    target = inbox_root / removed.name
    sibling = inbox_root / kept.name
    manifest = ImmutableImportPackageV1.from_canonical_bytes((target / "manifest.json").read_bytes())
    item = manifest.objects[0]
    assert (target.stat().st_uid, (target / item.relative_path).stat().st_uid) == (0, 0)
    if scope_kind == "source_version":
        binding = replace(
            binding,
            trigger_object_kind=scope_kind,
            trigger_object_ref=item.source_version_ref,
            target_ref=item.source_version_ref,
        )
    source_ref = item.source_ref if scope_kind == "source_lineage" else None
    source_version_ref = item.source_version_ref if scope_kind == "source_version" else None
    inbox = PosixImportInbox(root=inbox_root)
    sibling_bytes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sibling.iterdir()}
    with pytest.raises(ImportInboxFilesystemError, match="import_maintenance_target_remaining"):
        inbox.maintain_workbench_copies(
            space_ref=binding.space_ref,
            observation_only=True,
            source_ref=source_ref,
            source_version_ref=source_version_ref,
        )
    # 上传行可先由暂存维护删除；封存 manifest 仍足以定位原 package_ref。
    (
        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(0, os.getegid()),
            observation_only=False,
            maintenance_lock=_cleanup_lock(store.root),
        )
    )
    assert not removed.exists() and target.exists()
    inbox.maintain_workbench_copies(
        space_ref=binding.space_ref,
        observation_only=False,
        source_ref=source_ref,
        source_version_ref=source_version_ref,
    )
    inbox.maintain_workbench_copies(
        space_ref=binding.space_ref,
        observation_only=True,
        source_ref=source_ref,
        source_version_ref=source_version_ref,
    )
    (
        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(0, os.getegid()),
            observation_only=True,
            maintenance_lock=_cleanup_lock(store.root),
        )
    )
    assert not target.exists() and not removed.exists()
    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sibling.iterdir()} == sibling_bytes
    assert kept.exists()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() != 0, reason="真实 root 导入副本身份")
@pytest.mark.parametrize("scope_kind", ("source_lineage", "source", "material"))
@pytest.mark.requires_root
async def test_native_erasure_orders_inbox_before_staging_and_rechecks_inbox(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    scope_kind: str,
) -> None:
    """实际维护入口区分来源与材料；先清原导入副本，再清上传，最后独立回读两处存储。"""
    from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES, APPLICATION_STORAGE_GENERATION
    from agent_contracts.deployment.native_application import (
        NativeApplicationRuntimeBindingV1,
        NativeApplicationServiceV1,
    )
    from deploy.workbench_host import native_erasure
    from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
    from knowledge_base.adapters.governance.application_binding import (
        BoundApplicationRuntimeV1,
        NativeApplicationStorageIdentityV1,
    )
    from lyraflock_server import upload_erasure

    store, governed, removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    run_ref = new_reference()
    installation = installation_for(tmp_path, knowledge_run_ref=run_ref)
    inbox_root = installation.knowledge_inbox_root
    assert inbox_root is not None
    inbox_root.mkdir(parents=True, mode=0o750)
    inbox_root.chmod(0o750)
    for upload in (removed, kept):
        await _prepare(store, inbox_root, upload.name)
    item = ImmutableImportPackageV1.from_canonical_bytes((removed / "manifest.json").read_bytes()).objects[0]
    if scope_kind != "source_lineage":
        governed = replace(
            governed,
            trigger_object_kind="operation",
            trigger_object_ref=governed.governance_operation_ref,
            target_ref=governed.governance_operation_ref,
            change_object_kind=scope_kind,
            change_object_ref=new_reference() if scope_kind == "material" else item.source_ref,
        )
    native = NativeApplicationRuntimeBindingV1(
        run_ref,
        APPLICATION_STORAGE_GENERATION,
        "storage_instance_fixture",
        str(tmp_path / "state"),
        str(store.root),
        str(tmp_path / "operation.lock"),
        APPLICATION_STATE_FILE_NAMES,
        str(tmp_path / "native-maintain"),
        "sha256:" + "a" * 64,
        ((str(tmp_path / "installation.json"), "sha256:" + "b" * 64),),
        tuple(
            NativeApplicationServiceV1(
                code,
                f"{code}.service",
                f"/etc/systemd/system/{code}.service",
                "sha256:" + "c" * 64,
                uid,
                uid,
            )
            for code, uid in (("backend", 1041), ("gateway", 1042))
        ),
    )
    binding = BoundApplicationRuntimeV1(
        native,
        NativeApplicationStorageIdentityV1(native.storage_generation, native.storage_instance),
        Path(native.state_root),
        Path(native.operation_lock_path),
        1,
        2,
        1,
        3,
        store.root,
        1,
        4,
    )
    original = {
        service.service_code: {
            "service_code": service.service_code,
            "service_unit": service.unit_name,
            "invocation_id": "a" * 32,
            "configuration_digest": native.service_configuration_digest(service.service_code),
        }
        for service in native.services
    }
    running = {code: {**identity, "status": "running", "process_id": 10001} for code, identity in original.items()}
    observed_steps: list[str] = []
    material_lookups: list[tuple[str, str]] = []
    for path in (store.root, *store.root.rglob("*")):
        os.chown(path, native.services[0].uid, native.services[0].gid)

    class MaterialCatalog:
        """只替代数据库元数据读取；来源改权误走材料反查必须立即失败。"""

        def __init__(self, **_kwargs: object) -> None:
            pass

        async def source_version_for_material(self, *, space_ref: str, material_ref: str) -> str:
            assert scope_kind == "material"
            material_lookups.append((space_ref, material_ref))
            return item.source_version_ref

    @contextmanager
    def shared(*_args: object, **kwargs: object) -> Iterator[None]:
        from app.filesystem.runtime_volume_locks import OperationLockMode

        assert kwargs["mode"] is OperationLockMode.SHARED_RUNTIME
        observed_steps.append("lock:enter")
        try:
            yield
        finally:
            observed_steps.append("lock:exit")

    class TracedInbox(PosixImportInbox):
        def maintain_workbench_copies(
            self,
            *,
            space_ref: str,
            source_ref: str | None = None,
            source_version_ref: str | None = None,
            observation_only: bool,
            preserved_package_refs: frozenset[str] = frozenset(),
        ) -> None:
            observed_steps.append("inbox:observe" if observation_only else "inbox:purge")
            super().maintain_workbench_copies(
                space_ref=space_ref,
                source_ref=source_ref,
                source_version_ref=source_version_ref,
                observation_only=observation_only,
                preserved_package_refs=preserved_package_refs,
            )

    async def stage(
        root: Path,
        database: PostgresDatabase,
        binding: ApplicationKnowledgeDeletionBindingV1,
        *,
        owner: tuple[int, int],
        maintenance_lock: Path,
        after_logical: Callable[[UploadLogicalCleanupInventory], Awaitable[None]],
        material_source_version_ref: str | None = None,
        observation_only: bool,
        maintain_copies: Callable[[frozenset[str]], None] | None = None,
    ) -> UploadLogicalCleanupInventory:
        observed_steps.append("staging:observe" if observation_only else "staging:purge")
        return await maintain_uploads_v1(
            root,
            database,
            binding,
            owner=owner,
            material_source_version_ref=material_source_version_ref,
            observation_only=observation_only,
            maintain_copies=maintain_copies,
            after_logical=after_logical,
            maintenance_lock=_cleanup_lock(root),
        )

    @asynccontextmanager
    async def bound_database(_installation: object, domain: str) -> AsyncIterator[PostgresDatabase]:
        """仅替代宿主 Secret 打开边界；使用真实 PostgreSQL 暂存域和同一文件根。"""
        assert domain == "wb_upload"
        yield store.database

    monkeypatch.setattr(
        native_erasure,
        "application_task_v1",
        lambda _payload: (
            SimpleNamespace(
                outbox_ref=governed.obligation_ref, input_digest="sha256:" + "e" * 64, host_boot_id="fixture"
            ),
            governed,
        ),
    )
    monkeypatch.setattr(native_erasure, "inspect_services_v1", lambda *_args, **_kwargs: running)
    monkeypatch.setattr(upload_erasure, "hold_bound_operation_lock", shared)
    monkeypatch.setattr(upload_erasure, "PostgresMaterialPreviewCatalogV1", MaterialCatalog)
    monkeypatch.setattr(upload_erasure, "PosixImportInbox", TracedInbox)

    class PhysicalBoundary:
        """宿主编排测试只替代独立物理执行边界，逻辑清理和文件副本仍使用真 PG/文件。"""

        def __init__(self, database: PostgresDatabase, *_args: object) -> None:
            self.database = database

        async def observe(self, _operation: str, revision: int, *, deadline: float) -> dict[str, object]:
            from app.infrastructure.storage.postgres_erasure import digest_records

            profile = self.database.profile
            return {
                "database_identity_digest": digest_records(
                    {
                        "instance_id": profile.instance_id,
                        "database_id": profile.database_id,
                        "storage_generation": profile.storage_generation,
                    }
                ),
                "cleanup_revision": revision,
                "relation_inventory_digest": "sha256:" + "1" * 64,
                "physical_inventory_digest": "sha256:" + "2" * 64,
                "wal_retired_through": "0" * 23 + "1",
            }

    monkeypatch.setattr(native_erasure, "require_maintenance_files", lambda _installation: None)
    monkeypatch.setattr(upload_erasure, "PostgresPhysicalErasure", PhysicalBoundary)
    monkeypatch.setattr(upload_erasure, "maintain_uploads_v1", stage)
    monkeypatch.setattr(native_erasure, "open_maintenance_database", bound_database)
    monkeypatch.setattr(
        native_erasure,
        "read_native_log_inventory_v1",
        lambda *_args, **_kwargs: SimpleNamespace(content_digest="sha256:" + "f" * 64, byte_count=0, record_count=0),
    )
    payload = {"task_input": {}, "original_processes": original}

    with pytest.raises(ValueError, match="upload_maintenance_target_remaining"):
        await native_erasure.inventory_v1(
            binding,
            installation,
            DeploymentPathsV1(),
            payload=payload,
            purge=False,
            budget=lambda: 10,
        )
    assert observed_steps == ["lock:enter", "staging:observe", "lock:exit"]
    observed_steps.clear()
    await native_erasure.inventory_v1(
        binding,
        installation,
        DeploymentPathsV1(),
        payload=payload,
        purge=True,
        budget=lambda: 10,
    )
    await native_erasure.inventory_v1(
        binding,
        installation,
        DeploymentPathsV1(),
        payload=payload,
        purge=False,
        budget=lambda: 10,
    )
    assert observed_steps == [
        "lock:enter",
        "staging:purge",
        "inbox:purge",
        "lock:exit",
        "lock:enter",
        "staging:observe",
        "inbox:observe",
        "lock:exit",
    ]
    assert material_lookups == (
        [(governed.space_ref, governed.change_object_ref)] * 3 if scope_kind == "material" else []
    )
    assert not (inbox_root / removed.name).exists() and not removed.exists()
    assert (inbox_root / kept.name).exists() and kept.exists()


@pytest.mark.parametrize("defect", ("permission", "unknown_file", "database_file"))
async def test_native_upload_inventory_refuses_unregistered_storage(
    tmp_path: Path, upload_maintenance_database: PostgresDatabase, defect: str
) -> None:
    """权限漂移、额外副本和遗留数据库文件都不能作为无残留证明通过。"""
    store, binding, removed, _kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    if defect == "permission":
        (removed / "document.pdf").chmod(0o604)
    elif defect == "unknown_file":
        (store.root / "copy.pdf").write_bytes(b"private copy")
    else:
        (store.root / "unmanaged-cache.bin").write_bytes(b"unmanaged private file")
    with pytest.raises(ValueError):
        (
            await maintain_uploads_v1(
                store.root,
                store.database,
                binding,
                owner=(os.geteuid(), os.getegid()),
                observation_only=False,
                maintenance_lock=_cleanup_lock(store.root),
            )
        )
    assert removed.exists()


async def _prepare(store: UploadStore, inbox_root: Path, upload_ref: str) -> None:
    """真实 root helper 复制在事务外，最终原子发布由原租约的短事务核验。"""
    lease = await store.begin_publication(upload_ref, "internal-admin")
    try:
        await prepare_import_directory(
            staging_root=store.root,
            inbox_root=inbox_root,
            upload_ref=upload_ref,
            upload_owner_uid=0,
            import_group_gid=os.getegid(),
            manifest_bytes=lease.manifest_bytes,
            finalize=lambda: store.finalize_publication(lease),
        )
    finally:
        await store.release_publication(lease)


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
async def test_cleanup_copy_phase_has_no_database_transaction_and_fences_writes(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
    postgres_upload_database: PostgresDatabase,
) -> None:
    """实际文件回调等待并发 PG 读取成功；普通角色写入立即被持久栅栏拒绝，无数据库锁等待。"""
    store, binding, _removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    runtime = UploadStore(store.root, postgres_upload_database)
    await postgres_upload_database.astart()
    loop = asyncio.get_running_loop()
    try:

        async def probe() -> None:
            assert (await runtime.read(kept.name, "internal-admin")).upload_ref == kept.name
            with pytest.raises(UploadError, match="upload_maintenance_active"):
                await runtime.create(
                    _request(),
                    binding.space_ref,
                    "internal-admin",
                    audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
                )
            async with postgres_upload_database.transaction() as tx:
                privileges = await tx.fetch_one(
                    "SELECT has_table_privilege(current_user,'upload_cleanup','SELECT') AS readable,"
                    "has_table_privilege(current_user,'upload_cleanup','UPDATE') AS writable"
                )
            assert privileges == {"readable": True, "writable": False}

        def copies(preserved: frozenset[str]) -> None:
            assert preserved == frozenset({kept.name})
            asyncio.run_coroutine_threadsafe(probe(), loop).result(timeout=3)

        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(os.geteuid(), os.getegid()),
            maintenance_lock=_cleanup_lock(store.root),
            observation_only=False,
            maintain_copies=copies,
        )
    finally:
        await postgres_upload_database.aclose()


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
async def test_physical_failure_retains_gate_until_same_scope_resumes(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
) -> None:
    """逻辑清理后的宿主失败不能提前解锁；重复原义务完成后允许无关上传，拒绝旧范围重插入。"""
    store, binding, removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    manifest = ImmutableImportPackageV1.from_canonical_bytes((removed / "manifest.json").read_bytes())
    item = manifest.objects[0]
    captured: list[UploadLogicalCleanupInventory] = []

    async def interrupted(logical: UploadLogicalCleanupInventory) -> None:
        captured.append(logical)
        raise OSError("injected physical evidence failure")

    with pytest.raises(OSError, match="physical evidence failure"):
        await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(os.geteuid(), os.getegid()),
            maintenance_lock=_cleanup_lock(store.root),
            observation_only=False,
            after_logical=interrupted,
        )
    assert not removed.exists() and (await store.read(kept.name, "internal-admin")).upload_ref == kept.name
    with pytest.raises(UploadError, match="upload_maintenance_active"):
        await store.create(
            _request(), binding.space_ref, "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
        )
    with pytest.raises(ValueError, match="other_obligation_pending"):
        await maintain_uploads_v1(
            store.root,
            store.database,
            replace(binding, governance_operation_ref=new_reference()),
            owner=(os.geteuid(), os.getegid()),
            maintenance_lock=_cleanup_lock(store.root),
            observation_only=False,
        )
    resumed = await maintain_uploads_v1(
        store.root,
        store.database,
        binding,
        owner=(os.geteuid(), os.getegid()),
        maintenance_lock=_cleanup_lock(store.root),
        observation_only=False,
    )
    assert resumed == captured[0]
    await store.create(
        _request(), binding.space_ref, "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    old_scope = _request().model_copy(
        update={
            "source_ref": item.source_ref,
            "previous_source_version_ref": item.source_version_ref,
            "relation_kind": "replaces",
            "source_label": "old-permission",
            "source_classification": "internal",
        }
    )
    with pytest.raises(UploadError, match="upload_access_revoked"):
        await store.create(
            old_scope, binding.space_ref, "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
        )


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
async def test_unrelated_cleanup_does_not_change_original_scope_proof(
    tmp_path: Path,
    upload_maintenance_database: PostgresDatabase,
) -> None:
    """其他来源的清理递增全局分配序列，原范围修订及摘要在独立观察中保持不变。"""
    store, binding, _removed, kept = await _uploads(tmp_path / "uploads", upload_maintenance_database)
    sibling = ImmutableImportPackageV1.from_canonical_bytes((kept / "manifest.json").read_bytes()).objects[0]
    first = await maintain_uploads_v1(
        store.root,
        store.database,
        binding,
        owner=(os.geteuid(), os.getegid()),
        maintenance_lock=_cleanup_lock(store.root),
        observation_only=False,
    )
    other = replace(
        binding,
        governance_operation_ref=new_reference(),
        trigger_object_ref=sibling.source_ref,
        target_ref=sibling.source_ref,
        change_object_ref=sibling.source_ref,
    )
    second = await maintain_uploads_v1(
        store.root,
        store.database,
        other,
        owner=(os.geteuid(), os.getegid()),
        maintenance_lock=_cleanup_lock(store.root),
        observation_only=False,
    )
    observed = await maintain_uploads_v1(
        store.root,
        store.database,
        binding,
        owner=(os.geteuid(), os.getegid()),
        maintenance_lock=_cleanup_lock(store.root),
        observation_only=True,
    )
    assert second.cleanup_revision > first.cleanup_revision and observed == first


@pytest.mark.usefixtures("upload_maintenance_lock_as_caller")
async def test_real_upload_erasure_binds_stable_independent_physical_proof(
    tmp_path: Path,
    exclusive_upload_maintenance_database: PostgresDatabase,
    postgres_exclusive_cluster_binding: PostgresTestResource,
) -> None:
    """真实上传记录删除后重写域关系、退休 WAL，并在另一事务回读相同原范围证明。"""
    import time
    from dataclasses import asdict

    from app.application.conversation.knowledge_external_inventory import ApplicationStagingInventoryV1
    from app.infrastructure.async_io import BoundedBlockingIoRunner
    from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
    from business_workbench.upload_maintenance import validate_cleanup_records

    store, binding, _removed, _kept = await _uploads(tmp_path / "uploads", exclusive_upload_maintenance_database)
    pgdata = postgres_exclusive_cluster_binding.pgdata
    assert pgdata is not None
    metadata = pgdata.stat()
    runner = BoundedBlockingIoRunner(max_workers=1)
    eraser = PostgresPhysicalErasure(
        store.database, ErasureFilesystem(pgdata, metadata.st_dev, metadata.st_ino), runner
    )
    facts: dict[str, object] = {}
    try:

        async def physical(logical: UploadLogicalCleanupInventory) -> None:
            facts.update(
                await eraser.execute(
                    logical.governance_operation_ref, logical.cleanup_revision, deadline=time.monotonic() + 30
                )
            )

        logical = await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(os.geteuid(), os.getegid()),
            maintenance_lock=_cleanup_lock(store.root),
            observation_only=False,
            after_logical=physical,
        )
        produced = ApplicationStagingInventoryV1.from_object(
            {
                **asdict(logical),
                "relation_rewrite_inventory_digest": facts["relation_inventory_digest"],
                "physical_inventory_digest": facts["physical_inventory_digest"],
                "wal_retired_through": facts["wal_retired_through"],
            }
        )

        async def observe(logical: UploadLogicalCleanupInventory) -> None:
            facts.update(
                await eraser.observe(
                    logical.governance_operation_ref, logical.cleanup_revision, deadline=time.monotonic() + 10
                )
            )

        observed = await maintain_uploads_v1(
            store.root,
            store.database,
            binding,
            owner=(os.geteuid(), os.getegid()),
            maintenance_lock=_cleanup_lock(store.root),
            observation_only=True,
            after_logical=observe,
        )
        assert observed == logical
        assert produced.physical_inventory_digest == facts["physical_inventory_digest"]
        async with store.database.transaction(read_only=True) as tx:
            await validate_cleanup_records(tx, require_idle=True)
    finally:
        await runner.aclose()
