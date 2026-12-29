"""工作台单元测试的授权会话。"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from unittest.mock import AsyncMock

    from business_workbench.accounts import AccountService, AccountSession


@pytest.fixture
def authorized_session() -> tuple[AccountService, AccountSession, str, AsyncMock]:
    """仅替代账户读取端口，保留真实 HTTP 来源、CSRF 校验和会话投影。"""
    from unittest.mock import Mock, create_autospec

    from business_workbench.account_contracts import AccountRole
    from business_workbench.accounts import AccountService, AccountSession, AccountStore

    session = AccountSession(
        session_ref="fixture-session", account_ref="fixture-account", username="fixture-admin",
        authorization_space_ref="fixture-space", credential_revision=1, authorization_revision=1,
        organization_context_ref="fixture-org", department_ref="fixture-dept", role=AccountRole.PLATFORM_ADMIN,
        csrf_token="fixture-csrf-token-for-http", expires_at=2_000_000.0, idle_expires_at=1_001_800.0,
    )
    store = create_autospec(AccountStore, instance=True)
    store.clock = Mock(return_value=1_000_000.0)
    reader: AsyncMock = store.read_session
    reader.return_value = session
    return AccountService(store), session, "fixture-session-cookie", reader
