"""验证工作台输入与服务端可信权限范围。"""

import pytest
from pydantic import ValidationError

from app.application.authorized_request_context import narrow_trusted_context_to_conversation_scope
from app.schemas.context import RequestedScope, TrustedContext
from app.schemas.conversation import ConversationMessageCreate
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context


def test_requested_scope_is_not_effective_scope() -> None:
    """外部请求范围与服务端有效范围是两个独立对象。"""

    requested = RequestedScope(scope_refs=["claimed:all"])
    trusted = build_test_trusted_context(scope_refs=("approved:read",), principal_id="principal-1")

    assert requested.scope_refs == ["claimed:all"]
    assert trusted.effective_scope.scope_refs == ["approved:read"]
    with pytest.raises(ValidationError):
        RequestedScope(scope_refs=["folder/context"])


def test_conversation_scope_ceiling_distinguishes_absent_empty_and_current_intersection() -> None:
    """区分不指定和指定空权限，并排除账号已被撤销的权限。"""

    current = build_test_trusted_context(
        scope_refs=("scope.current", "scope.shared"),
        principal_id="principal-scope-ceiling",
    )

    assert narrow_trusted_context_to_conversation_scope(current, None) is current
    assert narrow_trusted_context_to_conversation_scope(current, ()).effective_scope.scope_refs == []
    narrowed = narrow_trusted_context_to_conversation_scope(
        current,
        ("scope.future", "scope.shared"),
    )
    assert narrowed.effective_scope.scope_refs == ["scope.shared"]


def test_trusted_context_requires_identity_and_organization() -> None:
    """可信上下文必须由服务端身份、组织和有效范围共同构成。"""

    with pytest.raises(ValidationError):
        TrustedContext.model_validate({"effective_scope": {"scope_refs": ["approved:read"]}})


@pytest.mark.parametrize(("field", "value"), [
    ("claimed_identity_context", {"user_ref": "synthetic_user", "display_name": "用户名"}),
    ("claimed_identity_context", {"permissions": ["all"]}),
    ("claimed_organization_context", {"department_ref": "dept"}),
    ("page_context", {"page_context_ref": "page_ref"}),
    ("page_context", None),
    ("identity_source", "workbench"),
    ("principal_display_name", "用户名"),
    ("authority_claims", ["admin"]),
])
def test_conversation_rejects_identity_and_page_fields(field: str, value: object) -> None:
    """创建会话与发送消息均拒绝客户端身份、权限和页面字段，包括空值。"""
    for model, fields in (
        (ConversationCreateRequest, {}),
        (ConversationMessageCreate, {"message_text": "你好"}),
    ):
        with pytest.raises(ValidationError) as rejected:
            model.model_validate({**fields, field: value})
        assert [(e["loc"], e["type"]) for e in rejected.value.errors()] == [((field,), "extra_forbidden")]
