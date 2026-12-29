"""上传治理的持久范围栅栏；文件检查与删除不占数据库事务，失败只能续接原义务。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from pathlib import Path

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction
from business_workbench import upload_files
from business_workbench.storage_time import timestamp_microseconds
from business_workbench.upload_contracts import upload_source_identity
from business_workbench.upload_files import UploadError, complete_blocking, owned_upload_path, validate_upload_files

CLEANUP_DDL = (
    """CREATE TABLE upload_cleanup (
        operation_ref TEXT COLLATE "C" PRIMARY KEY, space_ref TEXT COLLATE "C" NOT NULL,
        scope_digest TEXT COLLATE "C" NOT NULL, scope_bytes BYTEA NOT NULL,
        cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=1), target_refs BYTEA NOT NULL,
        state TEXT COLLATE "C" NOT NULL CHECK(state IN ('preparing','logical_complete')),
        record_inventory_digest TEXT COLLATE "C", entry_inventory_digest TEXT COLLATE "C"
    )""",
    "CREATE INDEX upload_cleanup_space ON upload_cleanup(space_ref)",
    """CREATE TABLE upload_maintenance (
        singleton SMALLINT PRIMARY KEY CHECK(singleton=1), cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=0),
        active_operation_ref TEXT COLLATE "C" REFERENCES upload_cleanup(operation_ref),
        fence_epoch BIGINT NOT NULL DEFAULT 0 CHECK(fence_epoch>=0)
    )""",
    "INSERT INTO upload_maintenance(singleton,cleanup_revision) VALUES(1,0)",
)


@dataclass(frozen=True, slots=True)
class UploadLogicalCleanupInventory:
    """仅证明原治理范围的逻辑记录和文件无残留；宿主另附实际 PG 关系与 WAL 证明。"""

    root_device: str
    root_inode: str
    database_identity_digest: str
    governance_operation_ref: str
    scope_digest: str
    cleanup_revision: int
    record_inventory_digest: str
    entry_inventory_digest: str
    remaining_matches: int = 0
    independent_read: bool = True


def _digest(value: Mapping[str, object]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()


def _scope_bytes(binding: ApplicationKnowledgeDeletionBindingV1, material_version: str | None) -> bytes:
    """同一实际治理范围的缓存和答案义务共用栅栏，不因投影义务引用不同而重复扩大范围。"""
    normalized = replace(binding, obligation_ref=binding.governance_operation_ref, target_kind="grounded_answer")
    value = asdict(normalized)
    value.pop("schema_version")
    value["effective_at"] = normalized.effective_at.isoformat(timespec="microseconds")
    return canonical_json_bytes_v1({"binding": value, "material_version": material_version})


def _decode_scope(raw: bytes) -> tuple[ApplicationKnowledgeDeletionBindingV1, str | None]:
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or set(value) != {"binding", "material_version"}
        or canonical_json_bytes_v1(value) != raw
    ):
        raise ValueError("upload_cleanup_scope_invalid")
    context = value["binding"]
    if not isinstance(context, dict) or set(context) != {
        field.name for field in fields(ApplicationKnowledgeDeletionBindingV1) if field.init
    }:
        raise ValueError("upload_cleanup_scope_invalid")
    context["effective_at"] = datetime.fromisoformat(context["effective_at"])
    binding = ApplicationKnowledgeDeletionBindingV1(**context)
    material_version = value["material_version"]
    if material_version is not None:
        require_uuidv7_v1(material_version, field_name="material_source_version_ref")
    return binding, material_version


def _matches(row: PostgresRow, binding: ApplicationKnowledgeDeletionBindingV1, material_version: str | None) -> bool:
    if binding.trigger_object_kind == "operation" and int(row["confirmed_access_revision"]) >= binding.effect_revision:
        return False
    refs = json.loads(row["object_refs"])
    if not isinstance(refs, dict) or not isinstance(row["space_ref"], str):
        raise ValueError("upload_maintenance_references_invalid")
    source_ref, source_version_ref = upload_source_identity(refs)
    if material_version is not None:
        return row["space_ref"] == binding.space_ref and source_version_ref == material_version
    return binding.affects_material(
        space_ref=row["space_ref"],
        source_ref=source_ref,
        source_version_ref=source_version_ref,
        material_ref="",
    )


async def require_scope_allows_row(transaction: PostgresTransaction, row: PostgresRow) -> None:
    """已清除的旧访问修订不能重新插入；已按新修订重新确认的后续上传不受旧范围误伤。"""
    for scope in await transaction.fetch_all(
        "SELECT scope_bytes FROM upload_cleanup WHERE space_ref=%s", (row["space_ref"],)
    ):
        binding, material_version = _decode_scope(bytes(scope["scope_bytes"]))
        if _matches(row, binding, material_version):
            raise UploadError("upload_access_revoked")


async def validate_cleanup_records(
    transaction: PostgresTransaction, *, require_idle: bool = False,
) -> list[PostgresRow]:
    """校验范围与控制关系并返回同次读取的上传行；发布阶段可要求原治理栅栏已完成。"""
    controls = await transaction.fetch_all("SELECT * FROM wb_upload.upload_maintenance")
    if len(controls) != 1 or controls[0]["singleton"] != 1:
        raise ValueError("upload_cleanup_control_invalid")
    control = controls[0]
    if any(type(control[key]) is not int or control[key] < 0 for key in ("cleanup_revision", "fence_epoch")):
        raise ValueError("upload_cleanup_control_invalid")
    scopes = await transaction.fetch_all("SELECT * FROM wb_upload.upload_cleanup ORDER BY operation_ref")
    records = await transaction.fetch_all("SELECT * FROM wb_upload.upload ORDER BY upload_ref")
    references = {scope["operation_ref"] for scope in scopes}
    active = control["active_operation_ref"]
    if (active is not None and active not in references) or (require_idle and active is not None):
        raise ValueError("upload_cleanup_pending_or_unbound")
    revisions: set[int] = set()
    for scope in scopes:
        raw = bytes(scope["scope_bytes"])
        binding, version = _decode_scope(raw)
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        revision = scope["cleanup_revision"]
        if (
            raw != _scope_bytes(binding, version)
            or scope["scope_digest"] != digest
            or scope["operation_ref"] != binding.governance_operation_ref
            or scope["space_ref"] != binding.space_ref
            or type(revision) is not int
            or not 1 <= revision <= control["cleanup_revision"]
            or revision in revisions
        ):
            raise ValueError("upload_cleanup_scope_binding_invalid")
        revisions.add(revision)
        target_bytes = bytes(scope["target_refs"])
        targets = json.loads(target_bytes)
        if (
            not isinstance(targets, dict)
            or set(targets) != {"upload_refs"}
            or not isinstance(targets["upload_refs"], list)
            or canonical_json_bytes_v1(targets) != target_bytes
        ):
            raise ValueError("upload_cleanup_targets_invalid")
        refs = targets["upload_refs"]
        for reference in refs:
            require_uuidv7_v1(reference, field_name="upload_ref")
        if refs != sorted(set(refs)):
            raise ValueError("upload_cleanup_targets_invalid")
        matches = [row["upload_ref"] for row in records if _matches(row, binding, version)]
        if scope["state"] == "preparing":
            if active != scope["operation_ref"] or matches != refs:
                raise ValueError("upload_cleanup_pending_targets_invalid")
        elif scope["state"] != "logical_complete" or matches:
            raise ValueError("upload_cleanup_state_invalid")
        for key, member in (("record_inventory_digest", "records"), ("entry_inventory_digest", "entries")):
            expected = _digest({"scope": digest, member: []})
            if scope[key] != expected and not (active == scope["operation_ref"] and scope[key] is None):
                raise ValueError("upload_cleanup_inventory_invalid")
    return records


async def _verify_fence(transaction: PostgresTransaction, operation: str, epoch: int) -> None:
    control = await transaction.fetch_one(
        "SELECT active_operation_ref,fence_epoch FROM upload_maintenance WHERE singleton=1"
    )
    if control is None or (control["active_operation_ref"], control["fence_epoch"]) != (operation, epoch):
        raise ValueError("upload_maintenance_fence_changed")


async def perform_cleanup(
    root: Path,
    database: PostgresDatabase,
    binding: ApplicationKnowledgeDeletionBindingV1,
    *,
    clock: Callable[[], float],
    owner: tuple[int, int],
    maintenance_lock: Path,
    material_source_version_ref: str | None,
    observation_only: bool,
    maintain_copies: Callable[[frozenset[str]], None] | None,
    after_logical: Callable[[UploadLogicalCleanupInventory], Awaitable[None]] | None,
) -> UploadLogicalCleanupInventory:
    """OS 锁保护跨进程文件动作；PG 栅栏直到逻辑及宿主物理回读全部成功才解除。"""
    material = binding.trigger_object_kind == "operation" and binding.change_object_kind == "material"
    if material:
        require_uuidv7_v1(material_source_version_ref, field_name="material_source_version_ref")
    elif material_source_version_ref is not None:
        raise ValueError("upload_maintenance_scope_invalid")
    root_info = owned_upload_path(root, owner, directory=True)
    scope_raw = _scope_bytes(binding, material_source_version_ref)
    scope_digest = "sha256:" + hashlib.sha256(scope_raw).hexdigest()
    operation = binding.governance_operation_ref
    with hold_bound_operation_lock(
        maintenance_lock,
        mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
        owner_uid=0,
        owner_gid=0,
        expected_effective_uid=0,
    ):
        # 读取和领取是短事务；进程死亡留下原操作栅栏，时间流逝本身不能放行新写入。
        async with database.transaction() as transaction:
            await transaction.lock("wb_upload", "maintenance")
            control = await transaction.fetch_one("SELECT * FROM upload_maintenance WHERE singleton=1 FOR UPDATE")
            if control is None or control["active_operation_ref"] not in {None, operation}:
                raise ValueError("upload_maintenance_other_obligation_pending")
            previous = await transaction.fetch_one("SELECT * FROM upload_cleanup WHERE operation_ref=%s", (operation,))
            if previous is not None and (previous["scope_digest"], bytes(previous["scope_bytes"])) != (
                scope_digest,
                scope_raw,
            ):
                raise ValueError("upload_maintenance_scope_changed")
            rows = await transaction.fetch_all("SELECT * FROM upload ORDER BY upload_ref")
            targets = [row for row in rows if _matches(row, binding, material_source_version_ref)]
            now = timestamp_microseconds(clock())
            if any(
                row["publication_expires_at"] is not None and row["publication_expires_at"] > now for row in targets
            ):
                raise ValueError("upload_maintenance_target_publishing")
            if observation_only and targets:
                raise ValueError("upload_maintenance_target_remaining")
            if any(row["state"] == "receiving" for row in targets):
                raise ValueError("upload_maintenance_target_receiving")
            if observation_only and (previous is None or previous["state"] != "logical_complete"):
                raise ValueError("upload_maintenance_revision_missing")
            revision = control["cleanup_revision"] + 1 if previous is None else previous["cleanup_revision"]
            if previous is None:
                target_refs = canonical_json_bytes_v1({"upload_refs": [row["upload_ref"] for row in targets]})
                await transaction.execute(
                    "INSERT INTO upload_cleanup(operation_ref,space_ref,scope_digest,scope_bytes,"
                    "cleanup_revision,target_refs,state) "
                    "VALUES(%s,%s,%s,%s,%s,%s,'preparing')",
                    (operation, binding.space_ref, scope_digest, scope_raw, revision, target_refs),
                )
                await transaction.execute(
                    "UPDATE upload_maintenance SET cleanup_revision=%s WHERE singleton=1", (revision,)
                )
            elif previous["state"] == "logical_complete" and targets:
                raise ValueError("upload_maintenance_target_reappeared")
            if previous is not None and previous["state"] == "preparing":
                expected_targets = canonical_json_bytes_v1({"upload_refs": [row["upload_ref"] for row in targets]})
                if bytes(previous["target_refs"]) != expected_targets:
                    raise ValueError("upload_maintenance_target_set_changed")
            epoch = control["fence_epoch"] + 1
            await transaction.execute(
                "UPDATE upload_maintenance SET active_operation_ref=%s,fence_epoch=%s WHERE singleton=1",
                (operation, epoch),
            )

        await complete_blocking(validate_upload_files, root, rows, owner)
        if maintain_copies is not None:
            targeted = {row["upload_ref"] for row in targets}
            preserved = frozenset(row["upload_ref"] for row in rows if row["upload_ref"] not in targeted)
            await complete_blocking(maintain_copies, preserved)
        if not observation_only:
            for row in targets:
                await complete_blocking(upload_files.discard_upload_directory, root, row["upload_ref"])
            async with database.transaction() as transaction:
                await transaction.lock("wb_upload", "maintenance")
                await _verify_fence(transaction, operation, epoch)
                for row in targets:
                    affected = await transaction.execute(
                        "DELETE FROM upload WHERE upload_ref=%s AND revision=%s AND publication_epoch=%s",
                        (row["upload_ref"], row["revision"], row["publication_epoch"]),
                    )
                    if affected != 1:
                        raise ValueError("upload_maintenance_target_changed")
                await transaction.execute(
                    "UPDATE upload_cleanup SET state='logical_complete' WHERE operation_ref=%s", (operation,)
                )

        # 新事务独立回读记录，随后在事务外核文件；原栅栏仍阻止写入和迟到发布。
        async with database.transaction(read_only=True) as transaction:
            await _verify_fence(transaction, operation, epoch)
            remaining = await transaction.fetch_all("SELECT * FROM upload ORDER BY upload_ref")
            if any(_matches(row, binding, material_source_version_ref) for row in remaining):
                raise ValueError("upload_maintenance_target_remaining")
        await complete_blocking(validate_upload_files, root, remaining, owner)
        if not os.path.samestat(root_info, root.stat(follow_symlinks=False)):
            raise ValueError("upload_maintenance_root_changed")
        profile = database.profile
        result = UploadLogicalCleanupInventory(
            str(root_info.st_dev),
            str(root_info.st_ino),
            _digest(
                {
                    "instance_id": profile.instance_id,
                    "database_id": profile.database_id,
                    "storage_generation": profile.storage_generation,
                }
            ),
            operation,
            scope_digest,
            revision,
            _digest({"scope": scope_digest, "records": []}),
            _digest({"scope": scope_digest, "entries": []}),
        )
        if after_logical is not None:
            await after_logical(result)
        async with database.transaction() as transaction:
            await transaction.lock("wb_upload", "maintenance")
            await _verify_fence(transaction, operation, epoch)
            await transaction.execute(
                "UPDATE upload_cleanup SET record_inventory_digest=%s,entry_inventory_digest=%s WHERE operation_ref=%s",
                (result.record_inventory_digest, result.entry_inventory_digest, operation),
            )
            await transaction.execute("UPDATE upload_maintenance SET active_operation_ref=NULL WHERE singleton=1")
        return result
