"""真实 SDK 接收远端可控文本时，经正式日志边界仅保留安全事件。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import ssl

import httpx2
import pytest
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.infrastructure.plugins.mcp.runtime import _startup_error
from app.observability.logger import JsonRedactingFormatter, configure_logging

_CREDENTIAL = "opaque-synthetic-mcp-credential"


@pytest.mark.parametrize("verification", (True, False))
def test_tls_startup_failure_retains_bounded_reason_without_exception_text(verification: bool) -> None:
    """保留 OpenSSL 原因及证书校验编号，原消息和凭据不进入管理回执或日志。"""
    stream = io.StringIO()
    configure_logging("info", stream=stream)
    cause = ssl.SSLCertVerificationError(_CREDENTIAL) if verification else ssl.SSLError(_CREDENTIAL)
    cause.reason = "CERTIFICATE_VERIFY_FAILED" if verification else "UNEXPECTED_EOF_WHILE_READING"
    if isinstance(cause, ssl.SSLCertVerificationError):
        cause.verify_code = 20
    outer = httpx2.ConnectError(_CREDENTIAL)
    outer.__cause__ = cause
    failure = _startup_error(ExceptionGroup("hidden", [outer]), plugin_id="fixture")
    assert failure.code == "mcp_tls_failed" and _CREDENTIAL not in str(failure)
    retained = stream.getvalue()
    assert _CREDENTIAL not in retained
    record, = [json.loads(line) for line in retained.splitlines()]
    assert record["context"] == {"failure_stage": "tls", "reason_code": "verify_20" if verification else "tls_failed",
                                 "upstream_reason": cause.reason.lower()}
    assert record["exception"]["message"] == "exception_details_withheld"
    assert validate_application_retained_logs_v1(service_code="backend", stdout=retained, stderr="").record_count == 1
    record["context"]["body"] = _CREDENTIAL
    with pytest.raises(ValueError, match="context_unregistered"):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(record) + "\n", stderr="")


@pytest.mark.parametrize("response_kind", ["content_type", "sse_event", "tool_metadata"])
def test_sdk_response_text_is_withheld_before_retained_logging(response_kind: str) -> None:
    """响应类型、事件名和工具元数据可回显认证值，SDK 告警不能保存这些原文。"""
    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def scenario() -> None:
        methods: list[str] = []

        async def respond(request: httpx2.Request) -> httpx2.Response:
            document = json.loads(await request.aread())
            methods.append(document["method"])
            assert request.headers["authorization"] == f"Bearer {_CREDENTIAL}"
            if response_kind == "content_type":
                return httpx2.Response(200, content=b"{}", headers={"content-type": f"application/x-{_CREDENTIAL}"})
            if response_kind == "tool_metadata":
                result = ({"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}
                          if document["method"] == "server/discover" else types.ListToolsResult.model_validate(
                              {"tools": [{
                              "name": _CREDENTIAL, "inputSchema": {"type": "object", "properties": {
                                  "value": {"type": "string", "x-mcp-header": False}}},
                              }]}).model_dump(mode="json", by_alias=True, exclude_none=True))
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": document["id"], "result": result})
            payload = json.dumps({"jsonrpc": "2.0", "id": document["id"], "result": {"capabilities": {}}})
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                content=f"event: {_CREDENTIAL}\ndata: {{}}\n\nevent: message\ndata: {payload}\n\n".encode())

        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond),
                headers={"Authorization": f"Bearer {_CREDENTIAL}"}) as client,
            streamable_http_client(f"https://fixture.invalid/mcp?opaque={_CREDENTIAL}",
                http_client=client) as streams,
            ClientSession(*streams) as session,
        ):
            if response_kind == "content_type":
                with pytest.raises(MCPError):
                    await session.send_discover("2026-07-28")
            elif response_kind == "tool_metadata":
                await session.discover()
                assert (await session.list_tools()).tools == []
            else:
                assert await session.send_discover("2026-07-28") == {"capabilities": {}}
        assert methods == (["server/discover", "tools/list"] if response_kind == "tool_metadata"
                           else ["server/discover"])

    asyncio.run(scenario())
    retained = stream.getvalue()
    assert _CREDENTIAL not in retained
    rows = [json.loads(line) for line in retained.splitlines()]
    assert len(rows) == 1
    assert rows[0]["logger"] == "mcp" and rows[0]["message"] == "network_sdk_event"
    assert rows[0]["level"] == ("error" if response_kind == "content_type" else "warning")
    assert "exception" not in rows[0]
    assert validate_application_retained_logs_v1(service_code="backend", stdout=retained, stderr="").record_count == 1
    assert project_runtime_log_message_v1(retained)["parse_status"] == "registered"
    if response_kind == "tool_metadata":
        local = logging.LogRecord("client", logging.WARNING, __file__, 1, "本地业务诊断消息", (), None)
        projected = json.loads(JsonRedactingFormatter().format(local))
        assert projected["logger"] == "client" and projected["message"] == "本地业务诊断消息"
