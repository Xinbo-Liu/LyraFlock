"""导入预览的可读回执与同批公共资料的访问修订。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountStore, OperationActor
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    KnowledgeManagementPort,
)
from business_workbench.upload_contracts import UploadView, new_reference
from business_workbench.uploads import UploadStore
from knowledge_base.domain.governance.control import (
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.ports.control import ImportQueuePort, KnowledgeControlApplicationPort
from knowledge_base.ports.errors import (
    KnowledgeCommandError,
    KnowledgeCommandFailureV1,
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)
from knowledge_base.ports.publication import PublicationRepositoryPortV1
from lyraflock_server import import_queue
from lyraflock_server.import_queue import ImportPreviewObserver, ImportQueue
from tests.workbench_catalog_test_support import catalog_page

pytestmark = pytest.mark.anyio


async def test_preview_receipt_waits_for_readable_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录已有版本时，首屏读取失败或没有可见正文均不能生成成功回执。"""
    queue, accounts = Mock(spec=ImportQueuePort), Mock(spec=AccountStore)
    probe = SimpleNamespace(operation_ref=new_reference(), space_ref=new_reference(), package_ref=new_reference(),
                            request_digest=bytes(32))
    queue.claim_import_preview.return_value = probe
    actor = OperationActor("original-actor", "original-org", "authority", "team", AccountRole.MEMBER, frozenset())
    accounts.read_operation_actor.return_value = accounts.require_operation_actor.return_value = actor
    accounts.clock = lambda: 1_800_000_000
    management = Mock(spec=KnowledgeManagementPort)
    version = new_reference()
    management.page.return_value = SimpleNamespace(view="analysis", next_after_ref=None,
                                                   items=[SimpleNamespace(source_version_ref=version)])
    real_read = AsyncMock(side_effect=[KnowledgeManagementError("source_preview_content_unavailable", 503),
                                       SimpleNamespace(items=[]), SimpleNamespace(items=["readable"])])
    monkeypatch.setattr(import_queue, "read_preview_page", real_read)
    observer = ImportPreviewObserver(accounts, queue, management, Mock(), Mock())
    for _ in range(2):
        await observer.run_once()
        queue.finish_import_preview.assert_not_awaited()
    await observer.run_once()
    queue.finish_import_preview.assert_awaited_once_with(probe.space_ref, probe.package_ref, readable=True)
    call = real_read.await_args
    assert call is not None and call.args[-2:] == (probe.space_ref, version)
    snapshot = await call.args[2]()
    assert snapshot.user_account_ref == actor.account_ref


@pytest.mark.parametrize("owns", [True, False])
async def test_public_batch_only_rebinds_revisions_from_its_siblings(owns: bool) -> None:
    """同一上传身份只在中间修订全部可归因时更新请求摘要，外部变更保留原冲突。"""
    upload = Mock(spec=UploadView, operation_ref=new_reference(), space_ref=new_reference(),
                  expected_access_revision="1", state="queued", content_digest="sha256:" + "a" * 64)
    digest, sibling = "sha256:" + "b" * 64, new_reference()
    actor = OperationActor("original-actor", "fixture-organization", "authority", "fixture-dept",
                           AccountRole.PLATFORM_ADMIN, frozenset())
    accounts, control = Mock(spec=AccountStore), Mock(spec=KnowledgeControlApplicationPort)
    accounts.read_operation_actor.return_value = accounts.require_operation_actor.return_value = actor
    control.read_status.side_effect = KnowledgeReadError(KnowledgeReadFailureV1.NOT_FOUND)
    queue = Mock(spec=ImportQueuePort)
    queue.batch_owns_revisions.return_value = owns
    management = Mock(spec=KnowledgeManagementPort)
    management.page.side_effect = lambda query: catalog_page(query, {"items": [{
        "space_ref": upload.space_ref, "access_revision": "2", "audience_kind": "platform_public",
    }] if query.view.value == "space" else []})
    accepted = Mock(spec=OperationStatusV1, operation_ref=upload.operation_ref, space_ref=upload.space_ref,
                    command_type=OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, state=OperationStateV1.ACCEPTED)
    accepted.status_detail.to_json_object.return_value = {"import_manifest_digest": digest}
    control.accept.return_value = accepted
    if not owns:
        control.accept.side_effect = KnowledgeCommandError(
            KnowledgeCommandFailureV1.REJECTED, failure_code="space_access_revision_conflict",
        )
    worker = ImportQueue(Mock(spec=UploadStore), accounts, control, queue, management,
                         publications=Mock(spec=PublicationRepositoryPortV1), caller_uid=1001)
    result = await worker._advance(upload, digest, (sibling,))
    queue.batch_owns_revisions.assert_awaited_once_with(upload.space_ref, "1", "2", (sibling,))
    command = control.accept.await_args.args[0]
    assert command.expected_access_revision == (2 if owns else 1)
    if owns:
        original = accounts.read_operation_actor.await_args.kwargs["request_digest"]
        accounts.bind_batch_revision.assert_awaited_once_with(upload.operation_ref, original, command.request_digest)
        assert result == ("analyzing", None)
    else:
        accounts.bind_batch_revision.assert_not_awaited()
        assert result == ("ready_to_accept", "space_access_revision_conflict")
