"""工作台会话持久化与恢复校验使用登录时实际生成的凭据格式。"""

import base64
import hashlib

import pytest

from business_workbench.storage_validation import WorkbenchStorageValidationError, validate_account_row


def _session(first: int) -> dict[str, object]:
    """构造首个编码字符已知的 32 字节 CSRF 校验值。"""
    nonce = bytes([first << 2]) + bytes(31)
    return {
        "account_ref": "current_user",
        "session_ref": "d" * 64,
        "csrf_token": base64.urlsafe_b64encode(nonce).decode("ascii").rstrip("="),
        "token_digest": hashlib.sha256(nonce).hexdigest(),
        "credential_revision": 1,
        "authorization_revision": 1,
        "created_at": 1,
        "used_at": 2,
        "expires_at": 3,
    }


@pytest.mark.parametrize("first", range(64))
def test_session_recovery_accepts_the_full_urlsafe_alphabet(first: int) -> None:
    validate_account_row("session", _session(first))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("csrf_token", "A" * 42),
        ("csrf_token", "A" * 43 + "="),
        ("csrf_token", "A" * 42 + "B"),
        ("csrf_token", "a.b" + "A" * 40),
        ("csrf_token", "+" + "A" * 42),
        ("csrf_token", "A" * 43 + "\n"),
        ("token_digest", "f" * 63),
        ("token_digest", "f" * 63 + "g"),
        ("account_ref", "-reserved"),
        ("session_ref", "_reserved"),
    ],
)
def test_session_recovery_rejects_malformed_credentials_and_references(field: str, value: str) -> None:
    with pytest.raises(WorkbenchStorageValidationError):
        validate_account_row("session", {**_session(0), field: value})
