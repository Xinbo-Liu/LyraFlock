"""使用真实暂存包和应用数据库验证交接；知识控制端口由替身提供原操作事实。"""

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountError, AccountSession, AccountStore, OperationActor
from business_workbench.management_contracts import (
    KnowledgeIntakePort,
    KnowledgeManagementError,
    KnowledgeManagementPort,
    ManagementOperationOrigin,
)
from business_workbench.management_identity import SessionOperationOrigin
from business_workbench.storage_validation import validate_restored_upload_files
from business_workbench.upload_contracts import UploadRequest, UploadView, new_reference
from business_workbench.upload_files import (
    UploadError,
)
from business_workbench.upload_handoff import ImportPreparationPort, UploadHandoffCoordinator
from business_workbench.uploads import (
    QueueResult,
    UploadStore,
    receive_content,
)
from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.ports.control import ImportQueuePort, KnowledgeControlApplicationPort
from knowledge_base.ports.errors import (
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)
from knowledge_base.ports.publication import PublicationRepositoryPortV1
from lyraflock_server import import_queue
from lyraflock_server.import_queue import ImportQueue
from tests.workbench_catalog_test_support import catalog_page
from tests.workbench_postgres_test_support import create_upload_store

pytestmark = pytest.mark.anyio

_ORIGINAL_SESSION = AccountSession(
    session_ref="session", account_ref="original-actor", username="admin", authorization_space_ref="authority",
    credential_revision=1, authorization_revision=1, organization_context_ref="fixture-organization",
    department_ref="fixture-dept", role=AccountRole.PLATFORM_ADMIN, csrf_token="csrf",
    expires_at=1000, idle_expires_at=900,
)


async def _handoff(
    tmp_path: Path, workbench_upload_database: PostgresDatabase, *, batch_ref: str | None = None,
    rule_ref: str | None = None, position: int | None = None, size: int | None = None,
    space_ref: str | None = None, content: bytes = b"%PDF-1.4\n%%EOF\n", update_source: str | None = None,
    registered_at: datetime = datetime(2026, 9, 12, tzinfo=UTC),
) -> tuple[UploadHandoffCoordinator, UploadStore, Mock, Mock, AsyncMock, str]:
    """只替代固定准备、当前认证与 PG 控制端口；保留实际文件摘要及不可变包。"""
    store = await create_upload_store(tmp_path / "uploads", workbench_upload_database,
                                      clock=registered_at.timestamp)
    view = await store.create(
        UploadRequest(
            operation_ref=new_reference(), expected_access_revision="1", filename="source.pdf", size_bytes=len(content),
            batch_ref=batch_ref, batch_position=position, batch_size=size,
            source_ref=update_source, previous_source_version_ref=new_reference() if update_source else None,
            relation_kind="replaces" if update_source else "initial",
            source_label="source.pdf" if update_source else None,
            source_classification="internal" if update_source else None,
        ),
        space_ref or new_reference(),
        "original-actor",
        audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE, rule_operation_ref=rule_ref,
    )

    async def body() -> AsyncIterator[bytes]:
        yield content

    (await receive_content(store, view.upload_ref, "original-actor", body()))
    _, package = await store.import_request(view.upload_ref, "original-actor")
    management = Mock(spec=KnowledgeIntakePort)
    management.page.side_effect = lambda query: catalog_page(
        query, {"items": [{"space_ref": view.space_ref}] if query.view.value == "space" else []}
    )
    management.status.side_effect = KnowledgeReadError(KnowledgeReadFailureV1.NOT_FOUND)
    preparation = Mock(spec=ImportPreparationPort)
    preparation.prepare.return_value = package.manifest_digest
    authorize = AsyncMock(return_value=SessionOperationOrigin(Mock(spec=AccountStore), _ORIGINAL_SESSION))
    coordinator = UploadHandoffCoordinator(
        store=store,
        # 故障注入替身：控制端口分别模拟未受理、已受理及暂时不可用结果。
        management=cast(KnowledgeIntakePort, management),
        # 故障注入替身：观察是否准备不可变包，以及已受理重放是否避免重复准备。
        preparation=cast(ImportPreparationPort, preparation),
        authorize=authorize,
        require_capability=lambda: None,
    )
    return coordinator, store, management, preparation, authorize, view.upload_ref


@pytest.mark.parametrize("same_source", (True, False))
async def test_restart_orders_batch_and_releases_failed_head(
    tmp_path: Path, workbench_upload_database: PostgresDatabase, same_source: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """相同字节的独立来源分别受理；同一来源的不同内容更新等待前件落定。"""
    batch, space = new_reference(), new_reference()
    target = new_reference() if same_source else None
    first, store, service, prepared, _, one = await _handoff(
        tmp_path, workbench_upload_database, batch_ref=batch, space_ref=space, update_source=target,
    )
    second, restarted, _, _, _, two = await _handoff(
        tmp_path, workbench_upload_database, batch_ref=batch, space_ref=space,
        update_source=target,
        content=b"%PDF-1.4\nsecond\n%%EOF\n" if same_source else b"%PDF-1.4\n%%EOF\n",
    )
    assert (await first.submit(one)).state == (await second.submit(two)).state == "queued"
    assert (await first.submit(one)).state == "queued"
    service.accept.assert_not_awaited()
    prepared.prepare.assert_awaited_once()
    past_expiry = datetime(2026, 9, 12, tzinfo=UTC) + timedelta(days=2)
    assert await restarted.maintain(current_time=past_expiry) == 0
    head, tail = sorted((one, two))
    head_done = False
    visits: list[str] = []

    async def advance(view: UploadView, digest: str, siblings: tuple[str, ...]) -> QueueResult:
        assert digest.startswith("sha256:")
        assert siblings == ()
        visits.append(view.upload_ref)
        if view.upload_ref == head:
            return ("ready_to_accept", "upload_access_revoked") if head_done else ("analyzing", None)
        return "accepted", None

    await store.advance_queue(advance)
    await restarted.advance_queue(advance)
    assert visits == ([head, head] if same_source else [head, tail, head])
    if same_source:
        # 队首及等待同一来源的更新占满一页时，独立来源也可受理。
        monkeypatch.setattr("business_workbench.uploads._QUEUE_PAGE_SIZE", 2)
        third, _, _, _, _, independent = await _handoff(
            tmp_path, workbench_upload_database, batch_ref=new_reference(), space_ref=space,
            content=b"%PDF-1.4\nindependent\n%%EOF\n",
        )
        assert (await third.submit(independent)).state == "queued"
        await restarted.advance_queue(advance)
        assert visits[-2:] == [head, independent]
        assert (await restarted.read(tail, "original-actor")).state == "queued"
    head_done = True
    await asyncio.gather(restarted.advance_queue(advance), store.advance_queue(advance))
    assert visits.count(tail) == 1
    assert (await restarted.read(head, "original-actor")).failure_code == "upload_access_revoked"
    assert (await restarted.read(tail, "original-actor")).state == "accepted"


@pytest.mark.parametrize("all_ready", [False, True])
async def test_rule_offers_first_then_remaining_versions_after_receipt_replay(
    tmp_path: Path, workbench_upload_database: PostgresDatabase, all_ready: bool,
) -> None:
    """原上传只绑定首次规则，优先首份并把剩余回执合并为可重放的同一发布。"""
    batch, rule, space = new_reference(), new_reference(), new_reference()
    rows = []
    for position in range(3):
        # 持久登记顺序可以和用户指定的顺序相反。重启后两组都就绪时仍须先交指定首份。
        _, store, _, _, _, ref = await _handoff(
            tmp_path, workbench_upload_database, batch_ref=batch, space_ref=space, rule_ref=rule,
            position=position, size=3, registered_at=datetime(2026, 9, 12, 0, 0, 3 - position, tzinfo=UTC),
        )
        rows.append((ref, (await store.read(ref, "original-actor")).operation_ref))
    first, second, last = rows
    await store.mark_accepted(second[0], "original-actor")
    assert not await store.pending_rule_uploads()
    if all_ready:
        await store.mark_accepted(last[0], "original-actor")
    await store.mark_accepted(first[0], "original-actor")
    offer, = await store.pending_rule_uploads()
    assert offer.rule_ref == rule and offer.operations == (first[1],)
    await store.finish_rule_offer(offer, accepted=offer.operations)
    if not all_ready:
        assert not await store.pending_rule_uploads()
        await store.mark_accepted(last[0], "original-actor")
    # 暂存期限先于知识控制面的回执到达，清理原始字节后仍须按原修订完成交接。
    past_expiry = datetime(2026, 9, 14, tzinfo=UTC)
    assert await validate_restored_upload_files(store) == 3
    assert await store.maintain(current_time=past_expiry) == 3
    assert not (store.root / second[0]).exists()
    assert await validate_restored_upload_files(store) == 2
    store.clock = lambda: past_expiry.timestamp()
    remaining, = await store.pending_rule_uploads()
    assert remaining.operations == tuple(sorted((second[1], last[1])))
    assert await store.pending_rule_uploads() == (remaining,)
    await store.finish_rule_offer(remaining, accepted=(second[1],))
    await store.finish_rule_offer(remaining, accepted=(second[1],))
    assert not await store.pending_rule_uploads()
    async with store._connection(read_only=True) as connection:
        refs = await connection.fetch_all(
            "SELECT operation_ref,object_refs::jsonb->>'rule_publication_ref' AS parent FROM upload WHERE space_ref=%s",
            (space,),
        )
    assert {row["operation_ref"]: row["parent"] for row in refs} == {
        second[1]: remaining.publication_ref, last[1]: None,
    }
    assert await validate_restored_upload_files(store) == 2
    assert await store.maintain(current_time=past_expiry) == 2
    assert await validate_restored_upload_files(store) == 0


async def test_queue_rechecks_authority_and_recovers_lost_wake_receipt(
    tmp_path: Path, workbench_upload_database: PostgresDatabase, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """撤权拒绝只影响本文件；后台重启后按相同受理记录恢复丢失的唤醒回执。"""
    coordinator, store, service, _, _, upload_ref = await _handoff(
        tmp_path, workbench_upload_database, batch_ref=new_reference(),
    )
    _, package = await store.import_request(upload_ref, "original-actor")
    view = await coordinator.submit(upload_ref)
    accounts, control = Mock(spec=AccountStore), Mock(spec=KnowledgeControlApplicationPort)
    receipts = import_queue.UploadQuestionReceipts(store, control)
    target = await receipts.bind_received_uploads("original-actor", (view.operation_ref,))
    assert target is not None and target.space_ref == package.space_ref
    assert target.versions[0].filename == view.filename
    assert [(v.source_ref, v.source_version_ref) for v in target.versions] == [
        (package.objects[0].source_ref, package.objects[0].source_version_ref),
    ]
    assert await receipts.bind_received_uploads("other-account", (view.operation_ref,)) is None
    management = Mock(spec=KnowledgeManagementPort)
    management.page.side_effect = service.page.side_effect
    management.import_wait_reason = None
    control.read_status.side_effect = KnowledgeReadError(KnowledgeReadFailureV1.NOT_FOUND)
    outcome = await receipts.import_outcomes("original-actor", target)
    assert not outcome.imported and not outcome.failed
    accounts.read_operation_actor.side_effect = AccountError("operation_actor_unavailable", 403)
    queue = Mock(spec=ImportQueuePort)
    queue.next_workbench_imports.return_value = ()
    worker = ImportQueue(store, accounts, control, queue, management,
                         publications=Mock(spec=PublicationRepositoryPortV1), caller_uid=1001)
    await worker.reconcile()
    assert (await store.read(upload_ref, "original-actor")).failure_code == "upload_access_revoked"
    control.accept.assert_not_awaited()
    await coordinator.submit(upload_ref)
    original = OperationActor("original-actor", "fixture-organization", "authority", "fixture-dept",
                              AccountRole.PLATFORM_ADMIN, frozenset())
    accounts.read_operation_actor.side_effect = None
    accounts.read_operation_actor.return_value = original
    accounts.require_operation_actor.return_value = original
    accepted = Mock(spec=OperationStatusV1, operation_ref=view.operation_ref, space_ref=view.space_ref,
                    command_type=OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, state=OperationStateV1.ACCEPTED)
    accepted.status_detail.to_json_object.return_value = {"import_manifest_digest": package.manifest_digest}
    control.accept.return_value = accepted
    management.resume.side_effect = OSError("wake receipt lost")
    await worker.reconcile()
    control.accept.assert_awaited_once()
    control.read_status.side_effect = None
    control.read_status.return_value = accepted
    queue.next_workbench_imports.return_value = (view.operation_ref,)
    await worker.reconcile()
    await worker.wake_next()
    management.resume.side_effect = None
    management.resume.return_value = None
    restarted = ImportQueue(store, accounts, control, queue, management,
                            publications=Mock(spec=PublicationRepositoryPortV1), caller_uid=1001)
    await restarted.reconcile()
    await restarted.wake_next()
    assert (await store.read(upload_ref, "original-actor")).state == "accepted"
    assert management.resume.await_count == 2
    control.accept.assert_awaited_once()
    # 已交接的操作限频，单个操作暂时失联仍在同轮唤醒其余已就绪文件。
    peer = Mock(spec=OperationStatusV1, operation_ref=new_reference(), state=OperationStateV1.ACCEPTED)
    delayed = Mock(spec=OperationStatusV1, operation_ref=new_reference(), state=OperationStateV1.ACCEPTED)
    queue.next_workbench_imports.return_value = (view.operation_ref, delayed.operation_ref, peer.operation_ref)
    control.read_status.side_effect = [OSError("temporary unavailable"), peer, delayed]
    await restarted.wake_next()
    management.resume.assert_awaited_with(peer)
    await restarted.wake_next()
    management.resume.assert_awaited_with(delayed)
    await restarted.wake_next()
    assert management.resume.await_count == 4
    # 宿主容量是实例共享的。两个就绪文件只做一次容量检查，恢复后均沿原操作继续。
    clock = Mock(return_value=time.monotonic() + 31)
    monkeypatch.setattr(import_queue, "time", SimpleNamespace(monotonic=clock))
    queue.next_workbench_imports.return_value = (delayed.operation_ref, peer.operation_ref)
    control.read_status.side_effect = [delayed, delayed, peer]
    def defer(_status: OperationStatusV1) -> ImportWaitReason:
        management.import_wait_reason = ImportWaitReason.STORAGE
        return ImportWaitReason.STORAGE

    management.resume.side_effect = defer
    await restarted.wake_next()
    await restarted.wake_next()
    assert management.resume.await_count == 5
    management.import_wait_reason = None
    management.resume.side_effect = None
    await restarted.wake_next()
    assert [call.args[0] for call in management.resume.await_args_list[-2:]] == [delayed, peer]
    control.read_status.side_effect = None
    accepted.state = OperationStateV1.FAILED_TERMINAL
    accepted.failure_code = "import_package_rejected"
    assert view.created_at is not None
    accepted.completed_at = datetime.fromisoformat(view.created_at) + timedelta(seconds=3)
    await restarted.reconcile()
    finished = await store.read(upload_ref, "original-actor")
    assert (finished.state, finished.failure_code) == ("accepted", "import_package_rejected")
    assert (await receipts.import_outcomes("original-actor", target)).failed
    assert '"phase":"upload_to_import_end","state":"failed"' in capsys.readouterr().err


async def test_committed_operation_survives_local_mark_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workbench_upload_database: PostgresDatabase
) -> None:
    """PG 已提交后拒绝不匹配的即时及重放回执；本地标记失败只沿原操作对账。"""
    coordinator, store, management, preparation, _, reference = await _handoff(
        tmp_path, workbench_upload_database
    )
    draft, package = await store.import_request(reference, "original-actor")
    now = datetime(2026, 9, 12, tzinfo=UTC)
    status = OperationStatusV1(
        draft.operation_ref,
        package.space_ref,
        OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
        OperationStateV1.ACCEPTED,
        None,
        None,
        now,
        None,
        OperationStatusDetailV1(
            {
                "import_manifest_digest": package.manifest_digest,
                "progress": {
                    "phase": "queued",
                    "needs_refresh": True,
                    "next_action": "wait",
                    "next_attempt_at": None,
                    "reason_code": None,
                    "evaluation_run_ref": None,
                    "task_types": [],
                },
            }
        ),
        now,
    )

    async def committed(
        command: AdministrativeCommandRequestV1,
        *,
        origin: ManagementOperationOrigin,
    ) -> OperationStatusV1:
        assert origin.authority.actor.user_account_ref == "original-actor"
        assert command.operation_ref == draft.operation_ref
        assert command.payload.to_canonical_object()["manifest_digest"] == package.manifest_digest
        management.status.side_effect = None
        management.status.return_value = status
        return replace(status, operation_ref=new_reference())

    management.accept.side_effect = committed
    mark = store.mark_accepted
    marking = Mock(side_effect=[UploadError("upload_storage_unavailable"), None])

    async def mark_accepted(upload_ref: str, account_ref: str) -> UploadView:
        marking()
        return await mark(upload_ref, account_ref)

    monkeypatch.setattr(store, "mark_accepted", mark_accepted)

    with pytest.raises(KnowledgeManagementError, match="upload_handoff_identity_conflict"):
        await coordinator.submit(reference)
    marking.assert_not_called()
    assert (await store.read(reference, "original-actor")).state == "ready_to_accept"
    with pytest.raises(UploadError, match="upload_storage_unavailable"):
        await coordinator.submit(reference)
    assert (await store.read(reference, "original-actor")).state == "ready_to_accept"
    management.status.return_value = replace(status, operation_ref=new_reference())
    with pytest.raises(KnowledgeManagementError, match="upload_handoff_identity_conflict"):
        await coordinator.submit(reference)
    management.status.return_value = status
    result = await coordinator.submit(reference)
    assert result.state == "accepted" and result.operation_ref == draft.operation_ref
    management.accept.assert_awaited_once()
    preparation.prepare.assert_awaited_once_with(reference)


async def test_prepared_package_does_not_cross_failed_authentication(
    tmp_path: Path, workbench_upload_database: PostgresDatabase,
) -> None:
    """同一份待受理原件在取消、失权、账户或组织变化后均保留，供重新核对。"""
    coordinator, store, management, preparation, authorize, reference = await _handoff(
        tmp_path, workbench_upload_database,
    )

    async def rejected(error: type[BaseException], reason: str | None = None) -> None:
        with pytest.raises(error, match=reason):
            await coordinator.submit(reference)
        management.accept.assert_not_awaited()
        preparation.prepare.assert_awaited_once_with(reference)
        assert (await store.read(reference, _ORIGINAL_SESSION.account_ref)).state == "ready_to_accept"
        preparation.prepare.reset_mock(side_effect=True)

    preparation.prepare.side_effect = asyncio.CancelledError()
    await rejected(asyncio.CancelledError)
    origin = authorize.return_value
    authorize.side_effect = (origin, AccountError("session_unavailable", 401))
    await rejected(AccountError, "^session_unavailable$")

    next_session = replace(_ORIGINAL_SESSION, session_ref="other-session")
    for changed in (
        replace(next_session, account_ref="other-account"),
        replace(next_session, organization_context_ref="other-organization"),
    ):
        authorize.side_effect = (origin, SessionOperationOrigin(Mock(spec=AccountStore), changed))
        await rejected(KnowledgeManagementError, "^upload_handoff_identity_conflict$")
