"""在真实的工作台和 PostgreSQL 上校验会话、附件和消息授权。"""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.infrastructure.postgres import PostgresDatabase
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
    isolate_task_dependencies,
)
from tests.json_test_support import json_body as _json_body
from tests.json_test_support import json_object as _json_object

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]

_ORIGIN = "https://workbench.example.internal"
_API = "/business-workbench-api/v1"


@pytest.fixture
def client(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    """从账号服务获取独立 Cookie 和 CSRF 凭据，全程不注入请求身份。"""
    isolate_task_dependencies(monkeypatch)
    plan = _plan(Path(__file__).resolve().parents[3], tmp_path / "state", postgres_test_databases)
    password = secrets.token_urlsafe(24)
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"], "admin", password,
        organization_context_ref="workbench_test_organization", department_ref="fixture-dept",
    )
    app = _application(plan, accounts, _static_root(tmp_path))
    with TestClient(app, base_url=_ORIGIN) as current:
        current.headers.update({"Origin": _ORIGIN})
        response = current.post(f"{_API}/account/login", json={"username": "admin", "password": password})
        assert response.status_code == 200
        session = response.json()
        current.headers.update({session["csrf_header"]: session["csrf_token"]})
        yield current


def _response_data(response: Response) -> dict[str, Any]:
    """确保响应成功且追踪来自本次请求。"""
    assert response.status_code == 200, response.text
    assert response.json()["trace_id"] == response.headers["X-Trace-Id"]
    return _json_object(response.json()["data"], "data")


def _create_conversation(client: TestClient) -> str:
    """通过与工作台相同的会话入口创建对话。"""
    return str(_response_data(client.post(f"{_API}/conversations", json={}))["conversation_id"])

def test_create_conversation_returns_sanitized_refs(client: TestClient) -> None:
    """创建会话只返回脱敏引用，不在 data 中重复 trace。"""
    response = client.post("/business-workbench-api/v1/conversations", json={})
    assert response.status_code == 200
    body = _json_body(response)
    assert body["success"] is True
    assert body["trace_id"].startswith("trc_")
    assert response.headers["X-Trace-Id"] == body["trace_id"]
    data = _json_object(body["data"], "data")
    assert data["conversation_id"].startswith("conv_")
    assert data["context_snapshot_ref"].startswith("ctxs_")
    assert data["context_snapshot_hash"].startswith("ctxh_")
    assert data["audit_ref"].startswith("aud_")
    assert "trace_id" not in data
    assert "credential_ref" not in data and "session_ref" not in data


def test_private_attachment_is_atomic_idempotent_and_conversation_scoped(client: TestClient) -> None:
    import hashlib
    import struct
    import zlib

    # 随机纹理样式行构成可解码的 PNG，原件超过 JSON 请求体上限。
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    pixels = b"".join(b"\x00" + bytes([n % 256]) * 400 for n in range(800))
    content = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 400, 800, 8, 0, 0, 0, 0))
    content += chunk(b"IDAT", zlib.compress(pixels, 0)) + chunk(b"IEND", b"")
    conversation = _create_conversation(client)
    other = _create_conversation(client)
    path = f"/business-workbench-api/v1/conversations/{conversation}/attachments"
    declaration = {"request_key": "image_one", "filename": "图像.png", "media_type": "image/png",
                   "size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    oversized = client.post(path, json={**declaration, "size_bytes": 64 * 1024**2 + 1})
    assert oversized.status_code == 400 and "64 MiB" in oversized.json()["error"]["details"]["size_bytes"]
    registered = client.post(path, json=declaration)
    assert registered.status_code == 200, registered.text
    ref = registered.json()["data"]["attachment_ref"]
    for query, status, code in (("unknown=value", 400, "CONVERSATION_INVALID"),
                                ("scope=value", 403, "SCOPE_DENIED")):
        rejected = client.get(f"{path}/{ref}?{query}")
        assert rejected.status_code == status and rejected.json()["error"]["code"] == code
    assert client.post(path, json=declaration).json()["data"]["attachment_ref"] == ref
    original = f"{path}/{ref}/content"
    headers = {"Content-Type": "application/octet-stream"}
    overflow = client.post(original, headers={**headers, "Content-Length": str(64 * 1024**2 + 1)}, content=b"")
    assert overflow.status_code == 413
    assert overflow.json()["error"]["details"] == oversized.json()["error"]["details"]
    for body, status, field in ((iter([b"short"]), 400, "size_bytes"), (content + b"x", 413, "size_bytes"),
                                (bytes(len(content)), 400, "sha256")):
        rejected = client.post(original, headers=headers, content=body)
        details = rejected.json()["error"]["details"]
        assert rejected.status_code == status and details["field"] == field
        assert "重新选择原文件" in details[field]
    for _ in range(2):
        assert client.post(original, headers=headers, content=content).json()["data"]["state"] == "ready"
    assert client.get(original, headers={"Accept": "application/octet-stream"}).content == content
    assert client.get(f"/business-workbench-api/v1/conversations/{other}/attachments/{ref}").status_code == 404
    sent = client.post(f"/business-workbench-api/v1/conversations/{conversation}/messages", json={
        "attachment_refs": [ref], "idempotency_key_ref": "only_image"})
    assert sent.status_code == 200, sent.text
    history = client.get(f"/business-workbench-api/v1/conversations/{conversation}").json()["data"]["messages"]
    assert next(m for m in history if m["role"] == "user")["display"]["attachments"] == [
        {"attachment_ref": ref, "filename": declaration["filename"]}]
    adopted = client.get(f"{path}/{ref}").json()["data"]
    assert adopted["state"] == "attached" and adopted["expires_at"] is None
    assert client.delete(f"/business-workbench-api/v1/conversations/{conversation}").status_code == 200
    assert client.get(original).status_code == 404


def test_message_request_resolves_trusted_context_once(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """用户消息只采用当前登录身份，不能使用伪造用户或通过请求头指定另一主体。"""
    from business_workbench.context import BusinessWorkbenchRequestContextProvider

    conversation = _create_conversation(client)
    original = BusinessWorkbenchRequestContextProvider.contexts
    contexts: list[str] = []

    def record(self: BusinessWorkbenchRequestContextProvider, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        contexts.append(result.identity.principal_id)
        return result

    monkeypatch.setattr(BusinessWorkbenchRequestContextProvider, "contexts", record)
    response = client.post(f"{_API}/conversations/{conversation}/messages",
        headers={"X-User-Id": "other_user", "X-Trace-Id": "other_trace"},
        json={"message_text": "请给出摘要", "idempotency_key_ref": "one_message"})
    assert response.status_code == 200, response.text
    assert len(contexts) == 1 and contexts[0] != "other_user"
    assert response.json()["trace_id"] == response.headers["X-Trace-Id"] != "other_trace"


def test_send_message_handles_missing_conversation(client: TestClient) -> None:
    """发送消息对不存在的会话返回公开 404。"""
    missing = client.post(
        "/business-workbench-api/v1/conversations/conv_missing/messages",
        json={"message_text": "请读取材料", "idempotency_key_ref": "missing_conversation"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "CONVERSATION_NOT_FOUND"


def test_delete_conversation_soft_deletes_api_state(client: TestClient) -> None:
    """删除会话后历史、详情、发送和 SSE 默认路径均不再读取该会话。"""
    conversation_id = _create_conversation(client)
    message = client.post(
        f"/business-workbench-api/v1/conversations/{conversation_id}/messages",
        json={"message_text": "请给出摘要", "idempotency_key_ref": "summary"},
    )
    assert message.status_code == 200
    deleted = client.delete(f"/business-workbench-api/v1/conversations/{conversation_id}")
    deleted_data = _response_data(deleted)
    repeated = client.delete(f"/business-workbench-api/v1/conversations/{conversation_id}")
    repeated_data = _response_data(repeated)
    history = _response_data(client.get("/business-workbench-api/v1/conversations"))
    detail = client.get(f"/business-workbench-api/v1/conversations/{conversation_id}")
    send = client.post(
        f"/business-workbench-api/v1/conversations/{conversation_id}/messages",
        json={"message_text": "删除后不应可发送", "idempotency_key_ref": "after_delete"},
    )
    task_ref = _response_data(message)["display"]["cards"][0]["task_ref"]
    events = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/rounds/1/stream")
    assert deleted.status_code == 200
    assert deleted_data["conversation_id"] == conversation_id
    assert deleted_data["deleted"] is True
    assert repeated.status_code == 200
    assert repeated_data["deleted_at"] == deleted_data["deleted_at"]
    assert conversation_id not in json.dumps(history, ensure_ascii=False)
    assert detail.status_code == 404
    assert send.status_code == 404
    assert events.status_code == 404
