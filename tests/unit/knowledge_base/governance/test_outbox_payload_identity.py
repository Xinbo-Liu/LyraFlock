"""验证 outbox 规范载荷字节和摘要必须与任务类型成对出现或同时缺省。"""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256

import pytest

from knowledge_base.domain.governance.outbox import (
    KnowledgeOutboxContractError,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)

_NON_PUBLISH_TYPES = tuple(value for value in OutboxTaskTypeV1 if value is not OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH)
_CANONICAL = b"{}"
_DIGEST = sha256(_CANONICAL).digest()


def _task(task_type: OutboxTaskTypeV1, canonical: bytes | None, digest: bytes | None) -> OutboxTaskV1:
    """通过完整领域入口恢复一项尚未领取的任务，证明字段由测试显式注入。"""

    return OutboxTaskV1(
        outbox_ref="018f0a12-3456-7001-8000-000000000001",
        space_ref="018f0a12-3456-7001-8000-000000000002",
        operation_ref="018f0a12-3456-7001-8000-000000000003",
        task_type=task_type,
        payload={},
        payload_canonical_bytes=canonical,
        payload_digest=digest,
        state=OutboxTaskStateV1.PENDING,
        attempt_count=0,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
        completed_at=None,
    )


@pytest.mark.parametrize("task_type", _NON_PUBLISH_TYPES)
@pytest.mark.parametrize("canonical,digest", ((None, _DIGEST), (_CANONICAL, None), (_CANONICAL, _DIGEST)))
def test_non_publish_tasks_reject_partial_or_complete_payload_proofs(
    task_type: OutboxTaskTypeV1,
    canonical: bytes | None,
    digest: bytes | None,
) -> None:
    """其他任务不能借由只提供摘要绕过访问发布专属的证明字段边界。"""

    with pytest.raises(KnowledgeOutboxContractError):
        _task(task_type, canonical, digest)


@pytest.mark.parametrize("task_type", _NON_PUBLISH_TYPES)
def test_non_publish_tasks_accept_both_proof_fields_absent(task_type: OutboxTaskTypeV1) -> None:
    """其余任务仍按原有合同省略两项证明，不引入额外配置或必填字段。"""

    task = _task(task_type, None, None)
    assert task.payload_canonical_bytes is None
    assert task.payload_digest is None
    assert task.payload_object() == {}


@pytest.mark.parametrize("canonical,digest", ((None, None), (None, _DIGEST), (_CANONICAL, None)))
def test_access_publish_tasks_require_both_proof_fields(canonical: bytes | None, digest: bytes | None) -> None:
    """访问发布任务缺少任一证明均不能进入领域。"""

    with pytest.raises(KnowledgeOutboxContractError, match="payload 规范字节身份与 task_type 不一致"):
        _task(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, canonical, digest)


@pytest.mark.parametrize(
    "canonical,digest",
    (
        (b'{"extra":1}', _DIGEST),
        (b"{ }", _DIGEST),
        (b"", _DIGEST),
        (_CANONICAL, b"x" * 32),
        (_CANONICAL, b""),
    ),
)
def test_access_publish_tasks_reject_inconsistent_proof_content(canonical: bytes, digest: bytes) -> None:
    """两项同时出现不代表通过；正文规范性和摘要内容仍须逐项一致。"""

    with pytest.raises(KnowledgeOutboxContractError):
        _task(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, canonical, digest)


def test_access_publish_tasks_preserve_valid_canonical_proofs() -> None:
    """合法配对证明原样保存，既有载荷快照仍与调用方隔离。"""

    task = _task(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, _CANONICAL, _DIGEST)
    assert task.payload_canonical_bytes == _CANONICAL
    assert task.payload_digest == _DIGEST
    returned = task.payload_object()
    returned["untrusted"] = True
    assert task.payload_object() == {}
