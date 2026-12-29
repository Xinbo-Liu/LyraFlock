"""评测和校准沿知识库已登记的发布父关系绑定原操作者，不接受客户端模拟身份。"""

from unittest.mock import AsyncMock

import pytest

from business_workbench.accounts import AccountError, AccountOperationReader, OperationActor
from deploy.workbench_host.evaluation_authority import load_workbench_operation_actor_v1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1

_CHILD = "01a07ab7-4ae4-799a-bec1-000000000701"
_PARENT = "01a07ab7-4ae4-799a-bec1-000000000700"


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ("direct", "publication"))
async def test_evaluation_actor_uses_original_digest_and_verified_publication_parent(origin: str) -> None:
    """独立受理直接读取；发布子操作必须以自身实际摘要反查原父操作及其摘要。"""
    accounts = AsyncMock(spec=AccountOperationReader)
    operations = AsyncMock(spec=PostgresControlOperationRepository)
    publications = AsyncMock(spec=PostgresPublicationRepositoryV1)
    actor = AsyncMock(spec=OperationActor)
    child_digest, parent_digest = b"c" * 32, b"p" * 32
    operations.read_operation_request_digest.return_value = child_digest
    accounts.read_operation_actor.side_effect = (
        [actor] if origin == "direct" else [AccountError("operation_origin_unavailable", 403), actor]
    )
    publications.parent.return_value = (_PARENT, parent_digest)
    assert await load_workbench_operation_actor_v1(accounts, operations, publications, operation_ref=_CHILD) is actor
    operations.read_operation_request_digest.assert_awaited_once_with(_CHILD)
    assert accounts.read_operation_actor.await_args_list[0].kwargs == {
        "operation_ref": _CHILD,
        "request_digest": child_digest,
    }
    if origin == "publication":
        publications.parent.assert_awaited_once_with(_CHILD, child_digest)
        assert accounts.read_operation_actor.await_args_list[1].kwargs == {
            "operation_ref": _PARENT,
            "request_digest": parent_digest,
        }
    else:
        publications.parent.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure", ("parent_missing", "parent_identity_missing", "account_disabled", "parent_unavailable")
)
async def test_evaluation_actor_rejects_unproven_parent_and_never_substitutes_current_user(failure: str) -> None:
    """来源缺失、原账号拒绝与数据库故障都向调用方传播，不回落到安装管理员。"""
    accounts = AsyncMock(spec=AccountOperationReader)
    operations = AsyncMock(spec=PostgresControlOperationRepository)
    publications = AsyncMock(spec=PostgresPublicationRepositoryV1)
    operations.read_operation_request_digest.return_value = b"c" * 32
    unavailable = AccountError("operation_origin_unavailable", 403)
    accounts.read_operation_actor.side_effect = unavailable
    publications.parent.return_value = None
    if failure == "parent_identity_missing":
        publications.parent.return_value = (_PARENT, b"p" * 32)
    elif failure == "account_disabled":
        accounts.read_operation_actor.side_effect = AccountError("operation_actor_unavailable", 403)
    elif failure == "parent_unavailable":
        publications.parent.side_effect = OSError("publication storage unavailable")
    with pytest.raises(OSError if failure == "parent_unavailable" else AccountError):
        await load_workbench_operation_actor_v1(accounts, operations, publications, operation_ref=_CHILD)
    assert accounts.read_operation_actor.await_count == (2 if failure == "parent_identity_missing" else 1)
    if failure == "account_disabled":
        publications.parent.assert_not_awaited()
