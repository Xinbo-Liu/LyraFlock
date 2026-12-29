"""使用 PostgreSQL 和真实原件验证上传登记、幂等交接、配额、到期恢复和事务回滚。"""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from app.infrastructure.postgres import PostgresDatabase, PostgresError
from business_workbench.storage_validation import prepare_restored_uploads
from business_workbench.upload_contracts import PublicUploadRights, UploadRequest, new_reference
from business_workbench.upload_files import (
    UploadError,
)
from business_workbench.uploads import (
    UploadStore,
    receive_content,
)
from tests.workbench_postgres_test_support import create_upload_store, unrecognized_registrations
from tests.workbench_upload_test_support import _CONTENT, _body, _request

pytestmark = pytest.mark.anyio


async def test_restore_drains_expired_batches_and_preserves_rule_receipts(
    tmp_path: Path, workbench_upload_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨页清理及公共批次解除等待后均须继续；待结算回执和未到期请求保留。"""
    created = datetime(2026, 9, 12, tzinfo=UTC)
    now = created + timedelta(days=2)
    store = await create_upload_store(tmp_path, workbench_upload_database, clock=created.timestamp)
    space = new_reference()
    monkeypatch.setattr("business_workbench.uploads._EXPIRY_PAGE_SIZE", 4)
    for _ in range(5):
        await store.create(_request(), space, "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE)
    rights = PublicUploadRights(
        basis_kind="owner_permission", evidence_digest="sha256:" + "a" * 64,
        evidence_location="synthetic-rights", provider_ref="synthetic-provider", content_owner_ref="owner",
        rights_valid_from=created, rights_valid_until=None, rights_expires_at=created + timedelta(days=30),
        platform_sharing_confirmed=True,
    )
    batch = new_reference()
    for accepted in (True, False):
        request = _request().model_copy(update={"batch_ref": batch, "public_rights": rights})
        public = await store.create(request, space, "owner", audience_kind=KnowledgeAudienceKind.PLATFORM_PUBLIC)
        await receive_content(store, public.upload_ref, "owner", _body())
        if accepted:
            await store.mark_accepted(public.upload_ref, "owner")
    pending = await store.create(
        _request(), space, "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
        rule_operation_ref=new_reference(),
    )
    await receive_content(store, pending.upload_ref, "owner", _body())
    await store.mark_accepted(pending.upload_ref, "owner")
    store.clock = now.timestamp
    current = await store.create(
        _request(), space, "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
    )
    assert await prepare_restored_uploads(store, now=now) == 2
    async with store.database.transaction(read_only=True) as connection:
        rows = await connection.fetch_all("SELECT upload_ref,state,manifest_bytes FROM upload ORDER BY upload_ref")
    assert {row["upload_ref"]: (row["state"], row["manifest_bytes"]) for row in rows} == {
        pending.upload_ref: ("accepted", None), current.upload_ref: ("awaiting_content", None),
    }
    assert not tuple(tmp_path.iterdir())


async def test_unsupported_domain_metadata_is_not_rewritten(
    tmp_path: Path,
    workbench_upload_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """结构登记不符合安装契约时失败关闭，禁止运行时补表或重写版本掩盖不兼容。"""
    store = await create_upload_store(tmp_path, workbench_upload_database)
    view = await store.create(
        _request(), new_reference(), "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    async with postgres_admin_database as admin:
        async with admin.transaction(read_only=True) as tx:
            record = await tx.fetch_one("SELECT * FROM wb_upload.upload")
        async for reason in unrecognized_registrations(admin, "wb_upload"):
            with pytest.raises(PostgresError, match=reason):
                await UploadStore(tmp_path, store.database).astart()
        async with admin.transaction(read_only=True) as tx:
            assert await tx.fetch_one("SELECT * FROM wb_upload.upload") == record
        assert await store.read(view.upload_ref, "owner") == view


async def test_current_database_reopen_preserves_registration_and_files(
    tmp_path: Path,
    workbench_upload_database: PostgresDatabase,
) -> None:
    """重复启动不能重置接收租约、摘要、修订、暂存文件或持久发布资格。"""
    store = await create_upload_store(tmp_path, workbench_upload_database)
    states = ("awaiting_content", "receiving", "ready_to_accept", "accepted")
    for state in states:
        view = await store.create(
            _request(), new_reference(), "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
        )
        if state == "receiving":
            _, _, path = await store.begin_receive(view.upload_ref, "owner")
            path.write_bytes(b"partial")
        elif state in {"ready_to_accept", "accepted"}:
            await receive_content(store, view.upload_ref, "owner", _body())
            if state == "accepted":
                await store.mark_accepted(view.upload_ref, "owner")
            await store.begin_publication(view.upload_ref, "owner")

    def file_contents() -> dict[Path, bytes]:
        return {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    records = "SELECT * FROM upload ORDER BY upload_ref"
    async with store.database.transaction(read_only=True) as tx:
        before = await tx.fetch_all(records)
    assert sorted(row["state"] for row in before) == sorted(states)
    files = file_contents()
    await UploadStore(tmp_path, store.database).astart()
    async with store.database.transaction(read_only=True) as tx:
        assert await tx.fetch_all(records) == before
        privileges = await tx.fetch_one("SELECT has_schema_privilege(current_user,'wb_upload','CREATE') AS allowed")
        assert privileges is not None and privileges["allowed"] is False
    assert file_contents() == files


async def test_connection_rolls_back_body_failure_and_rejects_reuse(
    tmp_path: Path,
    workbench_upload_database: PostgresDatabase,
) -> None:
    """事务体失败回滚真实写入，离开上下文的连接句柄不得再执行 SQL。"""
    store = await create_upload_store(tmp_path, workbench_upload_database)
    view = await store.create(
        _request(), new_reference(), "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    with pytest.raises(RuntimeError, match="^stop$"):
        async with store._connection() as tx:
            await tx.execute("UPDATE upload SET revision=123 WHERE upload_ref=%s", (view.upload_ref,))
            raise RuntimeError("stop")
    with pytest.raises(PostgresError, match="postgres_transaction_closed"):
        await tx.execute("SELECT 1")
    async with store.database.transaction() as read:
        row = await read.fetch_one("SELECT revision FROM upload WHERE upload_ref=%s", (view.upload_ref,))
        assert row is not None and row["revision"] == 1


async def test_upload_replay_isolation_and_manifest_handoff(
    tmp_path: Path, workbench_upload_database: PostgresDatabase
) -> None:
    """重传复用原身份，其他账户不可读；真实接收摘要进入现有不可变包校验器。"""
    instant = datetime(2026, 9, 12, tzinfo=UTC).timestamp()
    store = await create_upload_store(tmp_path / "uploads", workbench_upload_database, clock=lambda: instant)
    request, space = _request(), new_reference()
    view = await store.create(
        request, space, "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    assert (
        await store.create(request, space, "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE)
    ) == view
    with pytest.raises(UploadError, match="request_digest_conflict"):
        await store.create(
            request.model_copy(update={"filename": "changed.pdf"}),
            space,
            "internal-admin",
            audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
        )
    with pytest.raises(UploadError, match="upload_not_found"):
        await store.read(view.upload_ref, "other-account")
    received = await receive_content(store, view.upload_ref, "internal-admin", _body())
    assert received.state == "ready_to_accept"
    assert received.content_digest == "sha256:" + hashlib.sha256(_CONTENT).hexdigest()
    original, package = await store.import_request(view.upload_ref, "internal-admin")
    assert original.operation_ref == view.operation_ref
    assert package.space_ref == space and package.total_size_bytes == len(_CONTENT)
    assert (store.root / view.upload_ref / "document.pdf").read_bytes() == _CONTENT
    assert (await store.mark_accepted(view.upload_ref, "internal-admin")).state == "accepted"
    assert (await store.mark_accepted(view.upload_ref, "internal-admin")).revision == received.revision + 1


async def test_upload_lookup_by_original_operation_preserves_account_space_and_expiry(
    tmp_path: Path, workbench_upload_database: PostgresDatabase
) -> None:
    """创建回执丢失后精确找回原暂存；不能跨账户、空间或延长保留期。"""
    now = [datetime(2026, 10, 23, tzinfo=UTC).timestamp()]
    store = await create_upload_store(tmp_path, workbench_upload_database, clock=lambda: now[0])
    request, space = _request(), new_reference()
    original = await store.create(request, space, "uploader", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE)
    await store.create(_request(), space, "uploader", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE)
    found = await store.list_page("uploader", space_ref=space, operation_ref=request.operation_ref)
    assert [item["upload_ref"] for item in found["items"]] == [original.upload_ref]
    assert found["next_after_ref"] is None
    assert (await store.list_page("other", operation_ref=request.operation_ref))["items"] == []
    assert (await store.list_page("uploader", space_ref=new_reference(), operation_ref=request.operation_ref))[
        "items"
    ] == []
    assert (await store.list_page("uploader", operation_ref=new_reference()))["items"] == []
    now[0] += 24 * 60 * 60
    assert (await store.list_page("uploader", operation_ref=request.operation_ref))["items"] == []


@pytest.mark.parametrize("filename", ["资料.pdf", "项目资料" * 30 + "e\u0301.pdf"])
async def test_file_only_upload_does_not_invent_rights_or_business_date(
    tmp_path: Path, filename: str, workbench_upload_database: PostgresDatabase
) -> None:
    """仅上传文件也能形成规范分析包，身份取实际账户，缺少的使用条件保持未确认。"""
    store = await create_upload_store(
        tmp_path / "uploads", workbench_upload_database, clock=lambda: datetime(2026, 9, 12, tzinfo=UTC).timestamp()
    )
    request = UploadRequest(
        operation_ref=new_reference(), expected_access_revision="1", filename=filename, size_bytes=len(_CONTENT)
    )
    view = await store.create(
        request, new_reference(), "actual-uploader", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    await receive_content(store, view.upload_ref, "actual-uploader", _body())
    _, package = await store.import_request(view.upload_ref, "actual-uploader")
    manifest = json.loads(package.manifest_canonical_bytes)
    assert manifest["producer_ref"] == "actual-uploader"
    assert manifest["producer_identity_source"] == "workbench"
    assert manifest["rights_bases"] == manifest["rights_declarations"] == []
    assert package.objects[0].rights_basis_ref is None
    import unicodedata

    assert package.objects[0].original_filename == filename
    assert package.objects[0].relative_path == "document.pdf"
    assert package.objects[0].citation_source_label == unicodedata.normalize("NFC", filename)[:80]
    assert package.objects[0].business_effective_at is None
    assert manifest["acl_policies"][0]["policy_kind"] == "restricted"
    assert manifest["acl_policies"][0]["allow"]["user_account_refs"] == [
        {"identity_source": "workbench", "ref": "actual-uploader"},
    ]
    assert (
        await store.create(
            request, package.space_ref, "actual-uploader", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
        )
    ).upload_ref == view.upload_ref


async def test_failed_file_can_retry_and_deadline_does_not_wait_for_cleanup(
    tmp_path: Path, workbench_upload_database: PostgresDatabase
) -> None:
    """格式不符释放接收名额；精确到期立即拒绝，维护延迟不能延长暂存寿命。"""
    instant = [datetime(2026, 9, 12, tzinfo=UTC).timestamp()]
    store = await create_upload_store(tmp_path / "uploads", workbench_upload_database, clock=lambda: instant[0])
    view = await store.create(
        _request(), new_reference(), "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    with pytest.raises(UploadError, match="upload_format_mismatch"):
        await receive_content(store, view.upload_ref, "internal-admin", _body(b"x" * len(_CONTENT)))
    assert (await store.read(view.upload_ref, "internal-admin")).state == "awaiting_content"
    await receive_content(store, view.upload_ref, "internal-admin", _body())
    instant[0] += 24 * 60 * 60
    with pytest.raises(UploadError, match="upload_expired"):
        await store.import_request(view.upload_ref, "internal-admin")
    assert (await store.maintain()) == 1
    assert not (store.root / view.upload_ref).exists()


async def test_interrupted_receiver_is_released_by_existing_maintenance_call(
    tmp_path: Path, workbench_upload_database: PostgresDatabase
) -> None:
    """进程中断留下的接收占位按期限回收，不等待真实时间或新增重试任务。"""
    instant = [datetime(2026, 9, 12, tzinfo=UTC).timestamp()]
    store = await create_upload_store(tmp_path / "uploads", workbench_upload_database, clock=lambda: instant[0])
    view = await store.create(
        _request(), new_reference(), "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
    )
    _, _, partial = await store.begin_receive(view.upload_ref, "internal-admin")
    partial.write_bytes(b"%PDF-")
    instant[0] += 600
    await store.maintain()
    assert not partial.exists()
    assert (await store.read(view.upload_ref, "internal-admin")).failure_code == "upload_interrupted"
    assert (await receive_content(store, view.upload_ref, "internal-admin", _body())).state == "ready_to_accept"


async def test_space_filter_and_new_receive_release_only_expired_claims(
    tmp_path: Path, workbench_upload_database: PostgresDatabase
) -> None:
    """过滤发生在分页前；四个旧接收占位过期后可立即重传，旧写入身份不能提交。"""
    instant = [datetime(2026, 9, 12, tzinfo=UTC).timestamp()]
    store = await create_upload_store(tmp_path / "uploads", workbench_upload_database, clock=lambda: instant[0])
    spaces = (new_reference(), new_reference())
    views = [
        (
            await store.create(
                _request(), spaces[i % 2], "internal-admin", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE
            )
        )
        for i in range(4)
    ]
    claims = [(await store.begin_receive(view.upload_ref, "internal-admin")) for view in views]
    for _, _, path in claims:
        path.write_bytes(b"%PDF-")
    instant[0] += 600
    await store.begin_receive(views[0].upload_ref, "internal-admin")
    assert all(not path.exists() for _, _, path in claims)
    with pytest.raises(UploadError, match="upload_receiver_conflict"):
        await store.finish_receive(views[0].upload_ref, "internal-admin", claims[0][1], "sha256:" + "a" * 64)
    assert len((await store.list_page("internal-admin", space_ref=spaces[0]))["items"]) == 2
    assert (await store.list_page("other-account", space_ref=spaces[0]))["items"] == []


async def test_concurrent_uploads_cannot_overbook_shared_quota(
    tmp_path: Path,
    workbench_upload_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个首次上传同时登记时，共享预算只允许一个占用最后一份容量。"""
    from business_workbench import uploads

    store = await create_upload_store(tmp_path, workbench_upload_database)
    monkeypatch.setattr(uploads, "_UPLOAD_QUOTA_BYTES", len(_CONTENT))
    space = new_reference()
    results = await asyncio.gather(
        *(
            store.create(_request(), space, "owner", audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE)
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, UploadError)]
    assert len(failures) == 1 and failures[0].reason == "upload_quota_exceeded"
    async with store.database.transaction() as tx:
        row = await tx.fetch_one("SELECT count(*) AS total,sum(size_bytes) AS bytes FROM upload")
    assert row is not None and row["total"] == 1 and row["bytes"] == len(_CONTENT)
