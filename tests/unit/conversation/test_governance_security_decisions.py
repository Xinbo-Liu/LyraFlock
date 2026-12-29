"""幂等、请求配额与安全出站的规范决策测试。"""

from __future__ import annotations

from collections import deque

import pytest

from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.idempotency import (
    MessageIdempotencyReservation,
    message_idempotency_completion_required,
    resolve_message_idempotency_precheck,
)
from app.application.conversation.message_actor import http_message_actor
from app.application.request_governance import (
    InMemoryRequestGovernanceStore,
    LocalRequestGovernanceConfig,
    RateLimitRejection,
)
from app.schemas.conversation import ConversationMessageData, MessageFinishReason
from app.schemas.response import ErrorCode
from safe_upstream import (
    AllowedUpstreamHost,
    is_allowed_upstream_url,
    parse_allowed_upstream_hosts,
    validate_allowed_upstream_url,
)
from tests.identity_access_test_support import build_test_trusted_context
from tests.security_value_test_support import synthetic_http_url
from tests.unit.conversation.conversation_api_test_support import _local_request_governor

pytestmark = pytest.mark.anyio


def test_idempotency_completion_rejects_partial_context_and_replays_completed_response() -> None:
    """幂等完成参数必须全有或全无，已完成预留必须重放同一响应对象。"""

    with pytest.raises(ConversationServiceError) as exc_info:
        message_idempotency_completion_required(
            operation="message_send",
            idempotency_key_ref=None,
            request_hash=None,
            user_message_id=None,
            response=None,
        )
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert exc_info.value.status_code == 500
    response = ConversationMessageData(
        conversation_id="conv_security_decision",
        message_id="msg_security_decision",
        answer="已完成",
        finish_reason=MessageFinishReason.COMPLETED,
    )

    assert (
        resolve_message_idempotency_precheck(MessageIdempotencyReservation(status="replay", response=response))
        is response
    )


def test_upstream_allowlist_parser_rejects_invalid_shapes() -> None:
    """出站 host allowlist 必须归一合法条目并拒绝 URL、错误端口和错误类型。"""

    assert parse_allowed_upstream_hosts(None, "allowed") == ()
    assert parse_allowed_upstream_hosts(["EXAMPLE.invalid:8443", ""], "allowed") == (
        AllowedUpstreamHost("example.invalid", 8443),
    )
    with pytest.raises(ValueError, match="逗号分隔"):
        parse_allowed_upstream_hosts(123, "allowed")
    with pytest.raises(ValueError, match="只能包含 host"):
        parse_allowed_upstream_hosts("https://example.invalid/path", "allowed")
    with pytest.raises(ValueError, match="非法端口"):
        parse_allowed_upstream_hosts("example.invalid:99999", "allowed")


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (synthetic_http_url("user@example.invalid", "/path", scheme="https"), "用户名"),
        ("https://example.invalid/path?debug=1", "query"),
        (synthetic_http_url(":443", "/path", scheme="https"), "缺少 host"),
        ("https://example.invalid:bad/path", "端口非法"),
    ],
)
def test_upstream_url_validation_rejects_side_channels(url: str, message: str) -> None:
    """安全出站 URL 必须拒绝用户信息、query、缺失 host 和非法端口。

    参数:
        url（str）表示本轮待拒绝的合成 HTTPS URL。
        message（str）表示期望稳定错误中包含的原因片段。
    """

    with pytest.raises(ValueError, match=message):
        validate_allowed_upstream_url(
            url,
            (AllowedUpstreamHost("example.invalid"),),
            "upstream_url",
        )


def test_is_allowed_upstream_url_reports_allowed_and_denied_results() -> None:
    """布尔安全检查必须区分登记 host 与未登记 host，且不得抛出验证细节。"""

    allowed = (AllowedUpstreamHost("example.invalid"),)

    assert is_allowed_upstream_url("https://example.invalid/path", allowed, "upstream_url") is True
    assert is_allowed_upstream_url("https://denied.invalid/path", allowed, "upstream_url") is False


async def test_local_request_governor_rejects_in_flight_and_global_concurrency() -> None:
    """本地请求治理器必须直接拒绝同会话并发和全服务并发超限。"""
    governor = _local_request_governor(
        LocalRequestGovernanceConfig(
            message_account_rate_limit_per_minute=100,
            message_conversation_rate_limit_per_minute=100,
            message_rate_window_seconds=60,
            message_global_concurrency_limit=1,
            message_conversation_concurrency_limit=1,
        )
    )
    first = await governor.acquire_message_send(account_key="account_unit", conversation_id="conv_unit")
    assert not isinstance(first, RateLimitRejection)
    same_conversation = await governor.acquire_message_send(
        account_key="account_unit", conversation_id="conv_unit"
    )
    other_conversation = await governor.acquire_message_send(
        account_key="account_unit", conversation_id="conv_other"
    )
    assert isinstance(same_conversation, RateLimitRejection)
    assert same_conversation.reason == "conversation_message_in_flight"
    assert isinstance(other_conversation, RateLimitRejection)
    assert other_conversation.reason == "service_message_concurrency_limited"
    await first.release()
    after_release = await governor.acquire_message_send(
        account_key="account_unit", conversation_id="conv_other"
    )
    assert not isinstance(after_release, RateLimitRejection)
    await after_release.release()


async def test_local_request_governor_ignores_duplicate_lease_release() -> None:
    """消息请求租约重复释放不得放大全服务并发槽位。"""
    governor = _local_request_governor(
        LocalRequestGovernanceConfig(
            message_account_rate_limit_per_minute=100,
            message_conversation_rate_limit_per_minute=100,
            message_rate_window_seconds=60,
            message_global_concurrency_limit=1,
            message_conversation_concurrency_limit=1,
        )
    )
    first = await governor.acquire_message_send(account_key="account_unit", conversation_id="conv_first")
    assert not isinstance(first, RateLimitRejection)
    await first.release()
    await first.release()
    second = await governor.acquire_message_send(account_key="account_unit", conversation_id="conv_second")
    third = await governor.acquire_message_send(account_key="account_unit", conversation_id="conv_third")
    assert not isinstance(second, RateLimitRejection)
    assert isinstance(third, RateLimitRejection)
    assert third.reason == "service_message_concurrency_limited"
    await second.release()


async def test_local_request_governor_compacts_observed_stale_keys_without_future_pollution() -> None:
    """acquire 应清理自然过期 key，但当前键逻辑高水位不得提前清理未来或无关状态。"""
    store = InMemoryRequestGovernanceStore()
    governor = _local_request_governor(
        LocalRequestGovernanceConfig(
            message_account_rate_limit_per_minute=100,
            message_conversation_rate_limit_per_minute=100,
            message_rate_window_seconds=60,
            message_global_concurrency_limit=4,
            message_conversation_concurrency_limit=1,
        ),
        store=store,
    )
    store._message_timestamps["message_conversation", "conv_live"] = deque([-10000.0])
    store._message_timestamps["message_token", "account_unit"] = deque([-10000.0])
    store._message_timestamps["message_conversation", "conv_unrelated"] = deque([-10000.0])
    store._message_timestamps["message_token", "account_unrelated"] = deque([10000000000.0])
    lease = await governor.acquire_message_send(account_key="account_unit", conversation_id="conv_live")
    assert not isinstance(lease, RateLimitRejection)
    assert set(store._message_timestamps) == {
        ("message_token", "account_unit"),
        ("message_conversation", "conv_live"),
        ("message_token", "account_unrelated"),
    }
    assert list(store._message_timestamps["message_token", "account_unrelated"]) == [10000000000.0]
    await lease.release()


async def test_account_rate_budget_shared_across_credentials_and_conversations() -> None:
    """凭据轮换和分支委托不新增额度，另一个账号具备独立额度。"""
    original = build_test_trusted_context(scope_refs=("read",), principal_id="account_origin")
    other = build_test_trusted_context(scope_refs=("read",), principal_id="account_different")
    key = http_message_actor(original).account_rate_key
    assert original.identity.principal_id not in key
    limit = _local_request_governor(LocalRequestGovernanceConfig(
        message_account_rate_limit_per_minute=1, message_conversation_rate_limit_per_minute=1,
        message_rate_window_seconds=60, message_global_concurrency_limit=3, message_conversation_concurrency_limit=1,
    ))
    first = await limit.acquire_message_send(account_key=key, conversation_id="conv_request")
    assert not isinstance(first, RateLimitRejection)
    await first.release()
    for ref in ("rotated_session", "delegated_branch"):
        current = original.model_copy(update={"credential_ref": ref, "auth_session_ref": ref})
        renewed = http_message_actor(current)
        assert renewed.account_rate_key == key
        retry = await limit.acquire_message_send(account_key=renewed.account_rate_key, conversation_id="conv_next")
        assert isinstance(retry, RateLimitRejection) and retry.reason == "account_message_rate_limited"
    second = await limit.acquire_message_send(
        account_key=http_message_actor(other).account_rate_key, conversation_id="conv_other",
    )
    assert not isinstance(second, RateLimitRejection)
    await second.release()
