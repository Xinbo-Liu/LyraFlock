"""工作台任务列表与缺失会话的 HTTP 边界。"""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.postgres import PostgresDatabase
from business_workbench.transport import BUSINESS_WORKBENCH_API_VERSION_ROOT
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
    isolate_task_dependencies,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


@pytest.fixture
def authenticated_workbench(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    """由真实独立账户登录，使用同源请求和服务端下发的 CSRF 头。"""
    isolate_task_dependencies(monkeypatch)
    plan = _plan(Path(__file__).resolve().parents[3], tmp_path / "state", postgres_test_databases)
    username, password = "admin", "isolated session for task tests"
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"], username, password,
        organization_context_ref="workbench_test_organization", department_ref="fixture-dept",
    )
    origin = "https://workbench.example.internal"
    with TestClient(_application(plan, accounts, _static_root(tmp_path)), base_url=origin) as client:
        client.headers.update({"Origin": origin})
        login = client.post(f"{BUSINESS_WORKBENCH_API_VERSION_ROOT}/account/login",
                            json={"username": username, "password": password})
        assert login.status_code == 200
        session = login.json()
        client.headers.update({session["csrf_header"]: session["csrf_token"]})
        yield client


def test_task_list_returns_an_empty_collection_for_an_authenticated_owner_without_tasks(
    authenticated_workbench: TestClient,
) -> None:
    """新账号列表不含任何其他归属的任务。"""
    response = authenticated_workbench.get(f"{BUSINESS_WORKBENCH_API_VERSION_ROOT}/tasks")
    assert response.status_code == 200
    assert response.json()["data"]["items"] == []


def test_task_creation_preserves_the_original_conversation_visibility_error(
    authenticated_workbench: TestClient,
) -> None:
    """向不可见会话发消息必须拒绝且不会创建任务。"""
    response = authenticated_workbench.post(
        f"{BUSINESS_WORKBENCH_API_VERSION_ROOT}/conversations/conversation_missing/messages",
        json={"message_text": "概括资料"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "CONVERSATION_NOT_FOUND"
    assert authenticated_workbench.get(f"{BUSINESS_WORKBENCH_API_VERSION_ROOT}/tasks").json()["data"]["items"] == []
