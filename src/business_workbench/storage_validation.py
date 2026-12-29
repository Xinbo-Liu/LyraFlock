"""工作台恢复候选的持久事实与原件核验、会话撤销、租约失效和 OCR 中断。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from agent_contracts.foundation.references import is_canonical_base64url_32, is_wire_safe_reference
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.context import KnowledgeAudienceKind
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.infrastructure.postgres import PostgresRow, PostgresTransaction, utc_microseconds
from app.infrastructure.storage.postgres_backup.archive import digest_file
from business_workbench.account_audit import AccountAuditEntry
from business_workbench.account_contracts import AccountRole, workbench_username_valid_v1
from business_workbench.upload_contracts import (
    UploadRegistrationError,
    UploadRequest,
    read_registered_upload_request,
    read_upload_manifest,
    upload_rule_receipt,
    upload_source_identity,
)
from business_workbench.upload_files import (
    complete_blocking,
    registered_upload_directories,
    validate_upload_entries,
)
from business_workbench.uploads import (
    UploadStore,
)
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1


class WorkbenchStorageValidationError(ValueError):
    """完整持久事实或文件关系损坏，恢复候选必须保持关闭。"""


_PASSWORD_PHC = re.compile(r"\$argon2id\$v=19\$m=19456,t=2,p=1\$[A-Za-z0-9+/]{22}\$[A-Za-z0-9+/]{43}\Z")
_ROLES = frozenset(role.value for role in AccountRole)


def _text(row: Mapping[str, object], name: str) -> str:
    """必需文本拒绝其他类型，异常不回显字段值。"""
    value = row[name]
    if not isinstance(value, str):
        raise WorkbenchStorageValidationError("workbench_required_text_invalid")
    return value


def _integer(row: Mapping[str, object], name: str) -> int:
    """时间与修订使用严格整数，不接受布尔或数字文本。"""
    value = row[name]
    if type(value) is not int:
        raise WorkbenchStorageValidationError("workbench_required_integer_invalid")
    return value


def _reference(row: Mapping[str, object], name: str) -> str:
    """只接受冻结应用合同的非秘密安全引用。"""
    value = _text(row, name)
    if not is_wire_safe_reference(value):
        raise WorkbenchStorageValidationError("workbench_reference_invalid")
    return value


def validate_account_row(table: str, row: Mapping[str, object]) -> None:
    """覆盖账号、个人选择、会话、撤销、登录预算与后台操作授权行；密码散列只验证格式不重算。"""
    if table == "account":
        for name in ("account_ref", "organization_context_ref", "department_ref", "authorization_space_ref"):
            _reference(row, name)
        if (
            not workbench_username_valid_v1(_text(row, "username"))
            or row["role"] not in _ROLES
            or row["enabled"] not in {0, 1}
            or not _PASSWORD_PHC.fullmatch(_text(row, "password_hash"))
        ):
            raise WorkbenchStorageValidationError("workbench_account_shape_invalid")
        if min(_integer(row, "credential_revision"), _integer(row, "authorization_revision")) < 1:
            raise WorkbenchStorageValidationError("workbench_account_revision_invalid")
        if _integer(row, "login_attempts") < 0:
            raise WorkbenchStorageValidationError("workbench_login_attempts_invalid")
    elif table == "session":
        for name in ("session_ref", "account_ref"):
            _reference(row, name)
        # token_urlsafe(32) 的首字符也可以是连字符或下划线。
        if not is_canonical_base64url_32(row["csrf_token"]) or not re.fullmatch(
            r"[0-9a-f]{64}", _text(row, "token_digest")
        ):
            raise WorkbenchStorageValidationError("workbench_session_credential_invalid")
        if min(_integer(row, "credential_revision"), _integer(row, "authorization_revision")) < 1:
            raise WorkbenchStorageValidationError("workbench_session_revision_invalid")
        if not _integer(row, "created_at") <= _integer(row, "used_at") < _integer(row, "expires_at"):
            raise WorkbenchStorageValidationError("workbench_session_time_invalid")
    elif table == "session_revocation":
        _reference(row, "session_ref")
        _integer(row, "revoked_at")
    elif table == "login_budget":
        if row["singleton"] != 1 or _integer(row, "attempts") < 0:
            raise WorkbenchStorageValidationError("workbench_login_budget_invalid")
    elif table == "mcp_preference":
        for name in ("account_ref", "organization_context_ref", "plugin_id"):
            _reference(row, name)
    elif table == "account_audit":
        from agent_contracts.foundation.references import is_safe_trace_reference

        entry = AccountAuditEntry.model_validate(dict(row), strict=True)
        _reference(row, "account_ref")
        if entry.actor_ref is not None:
            _reference(row, "actor_ref")
        if (
            not re.fullmatch(r"[0-9a-f]{32}", entry.audit_ref)
            or not is_safe_trace_reference(entry.trace_id)
            or entry.revision != entry.previous_revision + 1
            or entry.previous_revision < 0
            or entry.occurred_at < 0
        ):
            raise WorkbenchStorageValidationError("workbench_account_audit_invalid")
    elif table == "operation_origin":
        for name in (
            "operation_ref",
            "account_ref",
            "organization_context_ref",
            "authorization_space_ref",
            "department_ref",
        ):
            _reference(row, name)
        require_uuidv7_v1(row["operation_ref"], field_name="operation_ref")
        digest = row["request_digest"]
        scopes = loads_strict_json(row["scope_refs"])
        if (
            row["role"] not in _ROLES
            or not isinstance(digest, bytes)
            or len(digest) != 32
            or not isinstance(scopes, list)
            or any(not isinstance(s, str) or not is_wire_safe_reference(s) for s in scopes)
        ):
            raise WorkbenchStorageValidationError("workbench_operation_origin_invalid")
        if len(set(scopes)) != len(scopes) or scopes != sorted(scopes):
            raise WorkbenchStorageValidationError("workbench_operation_scopes_not_canonical")
    else:
        raise WorkbenchStorageValidationError("workbench_account_table_unknown")


def validate_upload_row(row: Mapping[str, object]) -> UploadRequest:
    """核验整条上传登记并返回原始请求。"""
    return _validated_upload_binding(row)[0]


def _validated_upload_binding(row: Mapping[str, object]) -> tuple[UploadRequest, ImmutableImportPackageV1 | None]:
    """核对原始请求、对象、租约和状态，并保留已验证的交付清单。"""
    try:
        request = read_registered_upload_request(row)
    except UploadRegistrationError as error:
        raise WorkbenchStorageValidationError(str(error)) from error
    for name in ("upload_ref", "space_ref", "operation_ref"):
        require_uuidv7_v1(row[name], field_name=name)
    _reference(row, "account_ref")
    if row["audience_kind"] not in {"organization_private", "platform_public"}:
        raise WorkbenchStorageValidationError("upload_audience_invalid")
    if (row["audience_kind"] == "platform_public") != (request.public_rights is not None):
        raise WorkbenchStorageValidationError("upload_public_rights_mismatch")
    refs = loads_strict_json(row["object_refs"])
    if not isinstance(refs, dict):
        raise WorkbenchStorageValidationError("upload_object_refs_invalid")
    upload_source_identity(refs)
    for value in refs.values():
        require_uuidv7_v1(value, field_name="object_ref")
    state = _text(row, "state")
    if state not in {"awaiting_content", "receiving", "ready_to_accept", "queued", "analyzing", "accepted"}:
        raise WorkbenchStorageValidationError("upload_state_invalid")
    if _integer(row, "revision") < 1 or _integer(row, "created_at") >= _integer(row, "expires_at"):
        raise WorkbenchStorageValidationError("upload_revision_or_time_invalid")
    if state == "receiving":
        _reference(row, "receiver_ref")
        _integer(row, "receiver_expires_at")
    elif row["receiver_ref"] is not None or row["receiver_expires_at"] is not None:
        raise WorkbenchStorageValidationError("upload_receiver_state_invalid")
    manifest = row["manifest_bytes"]
    if manifest is None and upload_rule_receipt(
        state, refs, request=request, audience_kind=KnowledgeAudienceKind(_text(row, "audience_kind")),
    ) is not None:
        return request, None
    if state in {"ready_to_accept", "queued", "analyzing", "accepted"}:
        if not isinstance(manifest, bytes):
            raise WorkbenchStorageValidationError("upload_manifest_missing")
        return request, read_upload_manifest(row)
    if manifest is not None:
        raise WorkbenchStorageValidationError("upload_unfinished_manifest_invalid")
    return request, None


def _validate_accounts(rows: list[PostgresRow]) -> None:
    """逐项核验账户，已有账户的工作台须保留一个启用的平台管理员。"""
    for row in rows:
        validate_account_row("account", row)
    if rows and not any(row["enabled"] == 1 and row["role"] == AccountRole.PLATFORM_ADMIN.value for row in rows):
        raise WorkbenchStorageValidationError("workbench_enabled_platform_admin_missing")


async def validate_workbench_records(connection: PostgresTransaction) -> None:
    """在调用方事务内验证账号、上传和 OCR 事实，不借用有副作用的运行接口。"""
    from business_workbench.ocr.storage_validation import validate_ocr_records
    from business_workbench.upload_maintenance import validate_cleanup_records

    uploads = await validate_cleanup_records(connection)
    await validate_ocr_records(connection)
    _validate_accounts(await connection.fetch_all("SELECT * FROM wb_identity.account"))
    for table in ("account_audit", "session", "session_revocation", "login_budget", "operation_origin",
                  "mcp_preference"):
        for row in await connection.fetch_all(f"SELECT * FROM wb_identity.{table}"):
            validate_account_row(table, row)
    if (
        await connection.fetch_one(
            "SELECT 1 FROM wb_identity.session s JOIN wb_identity.account a USING(account_ref) "
            "WHERE s.credential_revision>a.credential_revision "
            "OR s.authorization_revision>a.authorization_revision LIMIT 1"
        )
        is not None
    ):
        raise WorkbenchStorageValidationError("workbench_session_future_revision")
    for row in uploads:
        validate_upload_row(row)


@dataclass(frozen=True, slots=True)
class WorkbenchRestoreSanitizationReport:
    """恢复时撤销的会话、接收租约、发布租约与 OCR 尝试数量。"""

    revoked_browser_sessions: int
    removed_browser_sessions: int
    interrupted_upload_receivers: int
    invalidated_upload_publications: int
    interrupted_ocr_attempts: int


async def sanitize_workbench_restore_in_transaction(
    connection: PostgresTransaction,
    *,
    now: datetime,
) -> WorkbenchRestoreSanitizationReport:
    """恢复时撤销浏览器凭据及旧租约，中断已开始的 OCR；原操作身份与历史结果保持原字节。"""
    from business_workbench.ocr.storage_validation import interrupt_ocr_attempts

    cutover = utc_microseconds(now)
    await validate_workbench_records(connection)
    revoked = await connection.execute(
        "INSERT INTO wb_identity.session_revocation(session_ref,revoked_at) "
        "SELECT session_ref,%s FROM wb_identity.session ON CONFLICT(session_ref) "
        "DO UPDATE SET revoked_at=GREATEST(wb_identity.session_revocation.revoked_at,EXCLUDED.revoked_at)",
        (cutover,),
    )
    removed = await connection.execute("DELETE FROM wb_identity.session")
    receivers = await connection.execute(
        "UPDATE wb_upload.upload SET receiver_expires_at=LEAST(receiver_expires_at,%s) WHERE state='receiving'",
        (cutover,),
    )
    publications = await connection.execute(
        "UPDATE wb_upload.upload SET publication_ref=NULL,publication_expires_at=NULL,"
        "publication_epoch=publication_epoch+1 WHERE publication_ref IS NOT NULL"
    )
    interrupted_ocr = await interrupt_ocr_attempts(connection, cutover)
    await connection.execute("UPDATE wb_ocr.consumer SET owner_ref=NULL,expires_at=0 WHERE singleton=1")
    await validate_workbench_records(connection)
    return WorkbenchRestoreSanitizationReport(revoked, removed, receivers, publications, len(interrupted_ocr))


async def prepare_restored_uploads(store: UploadStore, *, now: datetime) -> int:
    """冻结候选写入后，在同一时点清完可回收批次，再核验保留原件与交接回执。"""
    await store.astart()
    # 小批次也可能解除公共资料的同批等待；无清理进展才表示当前可回收项已处理完。
    while await store.maintain(current_time=now):
        pass
    return await validate_restored_upload_files(store)


async def validate_restored_upload_files(store: UploadStore) -> int:
    """核验已启动存储的恢复原件；调用方负责冻结候选写入并完成接收租约与暂存清理。"""
    root = store.root
    if not root.is_dir() or has_redirect_path_component(root):
        raise ValueError("upload_root_invalid")
    async with store.database.transaction(read_only=True) as connection:
        from business_workbench.upload_maintenance import validate_cleanup_records

        rows = await validate_cleanup_records(connection, require_idle=True)
    return await complete_blocking(_verify_restored_upload_files, store, rows)


def _verify_restored_upload_files(store: UploadStore, rows: list[PostgresRow]) -> int:
    """只读事务结束后，在线程内按同一批登记核对目录、清单与原件摘要。"""
    root = store.root
    info = root.stat()
    owner = (info.st_uid, info.st_gid)
    for row, directory in registered_upload_directories(root, rows):
        _, package = _validated_upload_binding(row)
        names = validate_upload_entries(directory, row, package, owner)
        if (
            row["state"] == "receiving"
            or row["publication_ref"] is not None
            or row["publication_expires_at"] is not None
        ):
            raise WorkbenchStorageValidationError("upload_restore_live_lease_remaining")
        if package is None:
            continue
        item = package.objects[0]
        if directory is None or "manifest.json" not in names or item.relative_path not in names:
            raise WorkbenchStorageValidationError("upload_restore_complete_files_missing")
        if (directory / "manifest.json").read_bytes() != row["manifest_bytes"]:
            raise WorkbenchStorageValidationError("upload_restore_manifest_bytes_mismatch")
        digest, size = digest_file(directory / item.relative_path)
        if ("sha256:" + digest, size) != (item.sha256, item.size_bytes):
            raise WorkbenchStorageValidationError("upload_restore_content_mismatch")
    return len(rows)
