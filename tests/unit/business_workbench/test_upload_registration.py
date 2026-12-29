"""上传登记、原件清单与规则回执的字段和读取约束。"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, utc_microseconds
from business_workbench.storage_validation import (
    WorkbenchStorageValidationError,
    validate_restored_upload_files,
    validate_upload_row,
)
from business_workbench.upload_contracts import PublicUploadRights, UploadRequest, create_import_manifest, new_reference
from business_workbench.upload_files import (
    validate_upload_files,
)
from business_workbench.upload_maintenance import _matches
from business_workbench.uploads import (
    UploadStore,
)
from tests.workbench_upload_test_support import _request

pytestmark = pytest.mark.anyio


def _upload_record(defect: str | None = None) -> tuple[UploadRequest, dict[str, Any]]:
    """从写方生成当前清单，再独立改变一侧登记或内容；可变回执不进入原清单。"""
    request = _request()
    now = datetime(2026, 9, 12, microsecond=123456, tzinfo=UTC)
    upload_ref, space_ref = new_reference(), new_reference()
    refs = {name: new_reference() for name in (
        "source_ref", "source_version_ref", "source_lineage_ref", "source_object_ref", "acl_policy_ref",
        "basis_ref", "declaration_ref",
    )}
    if defect == "public":
        request = request.model_copy(update={"public_rights": PublicUploadRights(
            basis_kind="owner_permission", evidence_digest="sha256:" + "b" * 64,
            evidence_location="synthetic-rights", provider_ref="provider", content_owner_ref="owner",
            rights_valid_from=now, rights_valid_until=None, rights_expires_at=now + timedelta(days=30),
            platform_sharing_confirmed=True,
        )})
    elif defect == "source_update":
        request = request.model_copy(update={
            "source_ref": refs["source_ref"], "previous_source_version_ref": new_reference(),
            "relation_kind": "supplements", "source_label": "补充资料",
            "source_classification": "internal_confidential",
        })
    audience = (KnowledgeAudienceKind.PLATFORM_PUBLIC if defect == "public"
                else KnowledgeAudienceKind.ORGANIZATION_PRIVATE)
    package = create_import_manifest(
        request, space_ref=space_ref, audience_kind=audience,
        producer_ref="uploader", package_ref=new_reference() if defect == "other_upload" else upload_ref,
        object_refs=refs, content_digest="sha256:" + "a" * 64, produced_at=now,
    )
    manifest = package.manifest_canonical_bytes
    if defect in {"multiple_objects", "size", "filename"}:
        document = json.loads(manifest)
        if defect == "multiple_objects":
            document["objects"].append({
                **document["objects"][0], "relative_path": "extra.pdf", "source_object_ref": new_reference(),
            })
        elif defect == "size":
            document["objects"][0]["size_bytes"] += 1
        else:
            document["objects"][0]["original_filename"] = "other.pdf"
        del document["manifest_digest"]
        document["manifest_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(document)).hexdigest()
        manifest = canonical_json_bytes_v1(document)
    if defect is None:
        refs["pending_rule_ref"] = new_reference()
        refs["rule_offer_ref"] = new_reference()
    if defect == "source":
        refs["source_ref"] = new_reference()
    row: dict[str, Any] = {
        "request_bytes": canonical_json_bytes_v1(request.model_dump(mode="json")),
        "operation_ref": request.operation_ref, "upload_ref": upload_ref,
        "space_ref": new_reference() if defect == "space" else space_ref,
        "account_ref": "other-account" if defect == "account" else "uploader",
        "audience_kind": audience.value, "state": "accepted" if defect is None else "ready_to_accept",
        "object_refs": canonical_json_bytes_v1(refs).decode(), "revision": 2,
        "created_at": utc_microseconds(now), "expires_at": utc_microseconds(now + timedelta(days=1)),
        "receiver_ref": None, "receiver_expires_at": None, "manifest_bytes": manifest,
        "size_bytes": request.size_bytes + 1 if defect == "registered_size" else request.size_bytes,
        "content_digest": "sha256:" + "a" * 64,
        "confirmed_access_revision": "2",
        "publication_ref": new_reference(), "publication_epoch": 1,
        "publication_expires_at": utc_microseconds(now + timedelta(seconds=60)), "failure_code": None,
    }
    if defect == "registered_operation":
        row["operation_ref"] = new_reference()
    elif defect == "noncanonical_request":
        row["request_bytes"] += b" "
    return request, row


@pytest.mark.parametrize("defect", [
    None, "public", "source_update", "other_upload", "multiple_objects", "size", "filename",
    "space", "account", "source", "registered_size",
])
def test_current_upload_row_requires_its_single_object_manifest(defect: str | None) -> None:
    """恢复清单须属于原登记；公开权利、来源更新和可变规则回执不改变原件绑定。"""
    request, row = _upload_record(defect)
    if defect in {None, "public", "source_update"}:
        assert validate_upload_row(row) == request
        if defect is None:
            refs = json.loads(row["object_refs"])
            refs["offered_rule_ref"] = refs.pop("pending_rule_ref")
            refs["rule_publication_ref"] = refs.pop("rule_offer_ref")
            row["object_refs"] = canonical_json_bytes_v1(refs).decode()
            assert validate_upload_row(row) == request
    else:
        reason = "upload_size_mismatch" if defect == "registered_size" else "upload_manifest_binding_invalid"
        with pytest.raises(ValueError, match=f"^{reason}$"):
            validate_upload_row(row)


@pytest.mark.parametrize(("reader", "defect"), [
    ("import", "space"), ("begin_publication", "space"), ("read_publication", "space"),
    ("queue", "space"), ("inventory", "space"), ("import", "registered_size"),
    ("import", "registered_operation"), ("import", "noncanonical_request"),
])
async def test_upload_readers_reject_mismatched_registration_before_handoff(
    tmp_path: Path, reader: str, defect: str,
) -> None:
    """导入、发布和文件读取须核对原始请求及空间；数据库替身提供单侧损坏的登记。"""
    _, row = _upload_record(defect)
    if reader == "begin_publication":
        row["publication_ref"] = row["publication_expires_at"] = None
    elif reader == "queue":
        row["state"] = "queued"
    connection = Mock(spec=PostgresTransaction)
    connection.fetch_one = AsyncMock(side_effect=[
        *([{"active_operation_ref": None}] if reader == "begin_publication" else []), row,
    ])
    database = MagicMock(spec=PostgresDatabase)
    database.transaction.return_value.__aenter__.return_value = connection
    store = UploadStore(tmp_path, database, clock=lambda: row["created_at"] / 1_000_000)
    advance = AsyncMock()
    with pytest.raises(ValueError, match="^upload_manifest_binding_invalid$"):
        if reader == "import":
            await store.import_request(row["upload_ref"], row["account_ref"])
        elif reader == "begin_publication":
            await store.begin_publication(row["upload_ref"], row["account_ref"])
        elif reader == "read_publication":
            await store.read_publication(row["upload_ref"])
        elif reader == "queue":
            await store._advance_upload(connection, row, advance)
        else:
            owner = tmp_path.stat()
            validate_upload_files(store.root, [row], (owner.st_uid, owner.st_gid))
    advance.assert_not_awaited()
    connection.execute.assert_not_awaited()
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize(("state", "receipt", "kind"), [
    pytest.param("accepted", "pending_rule_ref", None, id="accepted-pending_rule_ref"),
    pytest.param("accepted", "offered_rule_ref", None, id="accepted-offered_rule_ref"),
    pytest.param("accepted", None, None, id="accepted-None"),
    pytest.param("queued", "pending_rule_ref", None, id="queued-pending_rule_ref"),
    pytest.param("accepted", "pending_rule_ref", "public", id="public-pending_rule_ref"),
    pytest.param("accepted", "pending_rule_ref", "source_update", id="source_update-pending_rule_ref"),
    pytest.param("accepted", "pending_rule_ref", "source_ref", id="missing-source_ref"),
    pytest.param("accepted", "pending_rule_ref", "source_version_ref", id="missing-source_version_ref"),
])
async def test_restore_distinguishes_rule_receipts_from_missing_content(
    tmp_path: Path, state: str, receipt: str | None, kind: str | None,
) -> None:
    """私有初始资料的规则收件可无正文，原来源与版本仍用于治理；公共和更新资料不具此资格。"""
    request, row = _upload_record(kind if kind in {"public", "source_update"} else None)
    row.update(state=state, publication_ref=None, publication_expires_at=None, manifest_bytes=None)
    refs = json.loads(row["object_refs"])
    pending = refs.pop("pending_rule_ref", new_reference())
    publication = refs.pop("rule_offer_ref", new_reference())
    if receipt is not None:
        refs[receipt] = pending
        refs["rule_offer_ref" if receipt == "pending_rule_ref" else "rule_publication_ref"] = publication
    if kind in {"source_ref", "source_version_ref"}:
        del refs[kind]
    row["object_refs"] = canonical_json_bytes_v1(refs).decode()
    if kind in {"source_ref", "source_version_ref"}:
        with pytest.raises(ValueError, match=kind):
            validate_upload_row(row)
        return
    if state != "accepted" or receipt is None or kind in {"public", "source_update"}:
        with pytest.raises(WorkbenchStorageValidationError, match="upload_manifest_missing"):
            validate_upload_row(row)
        return
    assert validate_upload_row(row) == request
    binding = ApplicationKnowledgeDeletionBindingV1(
        space_ref=row["space_ref"], obligation_ref=new_reference(), governance_operation_ref=new_reference(),
        trigger_object_kind="source_lineage", trigger_object_ref=refs["source_ref"],
        target_kind="grounded_answer", target_ref=refs["source_ref"],
        effect_kind="committed_access_change", effect_ref=new_reference(), effect_digest="sha256:" + "b" * 64,
        effect_revision=3, effective_at=datetime(2026, 9, 12, tzinfo=UTC),
        change_object_kind="source", change_object_ref=refs["source_ref"],
    )
    assert _matches(row, binding, None)
    version = refs["source_version_ref"]
    binding = replace(binding, trigger_object_kind="source_version", trigger_object_ref=version, target_ref=version)
    assert _matches(row, binding, None)
    other_version = new_reference()
    assert not _matches(row, replace(binding, trigger_object_ref=other_version, target_ref=other_version), None)
    store = _restore_store(tmp_path, row)
    await store.astart()
    assert await validate_restored_upload_files(store) == 1
    assert not tuple(tmp_path.iterdir())


def _restore_store(root: Path, row: dict[str, Any]) -> UploadStore:
    """用单条登记和空闲的清理账本提供只读恢复快照。"""
    connection = Mock(spec=PostgresTransaction)
    connection.fetch_all = AsyncMock(side_effect=[
        [{"singleton": 1, "cleanup_revision": 0, "fence_epoch": 0, "active_operation_ref": None}],
        [], [row],
    ])
    database = MagicMock(spec=PostgresDatabase)
    database.transaction.return_value.__aenter__.return_value = connection
    return UploadStore(root, database)


async def test_restore_identifies_inconsistent_size_before_reading_files(tmp_path: Path) -> None:
    """原件目录缺失时，仍可从登记准确辨认请求大小不一致。"""
    _, row = _upload_record("registered_size")
    with pytest.raises(WorkbenchStorageValidationError, match="^upload_size_mismatch$"):
        await validate_restored_upload_files(_restore_store(tmp_path, row))


def test_initialization_retains_redirect_rejection(
    tmp_path: Path,
    symlink_path: Callable[..., None],
) -> None:
    """上传根拒绝重定向，外部目录不能被借作暂存区。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    payload = outside / "original"
    payload.write_bytes(b"unchanged")
    root = tmp_path / "uploads"
    symlink_path(root, outside, target_is_directory=True)
    with pytest.raises(ValueError, match="^upload_root_invalid$"):
        # 故障注入替身：路径拒绝不能读取或使用数据库。
        UploadStore(root, cast(PostgresDatabase, object()))
    assert payload.read_bytes() == b"unchanged"
