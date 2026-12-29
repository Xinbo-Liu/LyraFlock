"""中央诊断合同、凭据脱敏与异常证据测试。"""

from __future__ import annotations

import base64
import io
import json
import logging
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

import pytest
from pydantic import BaseModel

from agent_contracts.foundation.references import is_canonical_base64url_32
from agent_contracts.observability.diagnostics import (
    DIAGNOSTIC_REDACTED_TEXT,
    DiagnosticEvent,
    exception_diagnostic_from_exception,
    sanitize_diagnostic_text,
    sanitize_diagnostic_value,
)
from agent_contracts.observability.execution_context import ExecutionCorrelation, bind_execution_correlation
from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
from app.observability import diagnostics as diagnostic_observability
from app.observability import logger as logging_observability
from app.observability.health import ObservabilityEmitResult


@pytest.fixture
def diagnostic_log_stream(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """每例复用真实 formatter 与 handler 的唯一装配，结束时关闭本例资源并恢复 logger。"""
    stream = io.StringIO()
    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        yield stream
    finally:
        logger.setLevel(previous_level)
        handler.close()
        stream.close()


@dataclass(frozen=True)
class _NestedDiagnostic:
    """覆盖 dataclass 转换路径。"""

    path: str
    access_token: str


class _DiagnosticModel(BaseModel):
    """覆盖 Pydantic 转换路径。"""

    model_name: str
    nested: _NestedDiagnostic


def test_sanitizer_replaces_only_credentials_and_is_idempotent() -> None:
    """Header、URL 密码、查询凭据和嵌套键被替换，排障上下文保持原值。"""

    source = {
        "Authorization": "Bearer synthetic-token",
        "service_token": "service-secret-token",
        "session_cookie": "session=secret-cookie",
        "provider_credential": "provider-secret-value",
        "db_passphrase": "database-secret-value",
        "url": "https://service-user:service-password-invalid@provider.internal/v1?a=1&access_token=query-secret-invalid",
        "ip": "10.20.30.40/24",
        "path": "C:/runtime/materials/input.json",
        "object_id": "a" * 64,
        "token_count": 8192,
        "credential_file": "/run/secrets/provider",
        "payload": "用户原文：分析完整材料；model=qwen3:32b",
        "headers": [
            ["X-Request-ID", "request-123"],
            ["Set-Cookie", "session=secret-cookie; HttpOnly"],
            ["X-Request-ID", "request-456"],
        ],
    }

    sanitized = sanitize_diagnostic_value(source)

    assert sanitized == {
        "Authorization": DIAGNOSTIC_REDACTED_TEXT,
        "service_token": DIAGNOSTIC_REDACTED_TEXT,
        "session_cookie": DIAGNOSTIC_REDACTED_TEXT,
        "provider_credential": DIAGNOSTIC_REDACTED_TEXT,
        "db_passphrase": DIAGNOSTIC_REDACTED_TEXT,
        "url": ("https://service-user:<已脱敏>@provider.internal/v1?a=1&access_token=<已脱敏>"),
        "ip": "10.20.30.40/24",
        "path": "C:/runtime/materials/input.json",
        "object_id": "a" * 64,
        "token_count": 8192,
        "credential_file": "/run/secrets/provider",
        "payload": "用户原文：分析完整材料；model=qwen3:32b",
        "headers": [
            ["X-Request-ID", "request-123"],
            ["Set-Cookie", DIAGNOSTIC_REDACTED_TEXT],
            ["X-Request-ID", "request-456"],
        ],
    }
    assert sanitize_diagnostic_value(sanitized) == sanitized


def test_sanitizer_normalizes_camel_case_credential_keys_without_hiding_facts() -> None:
    """第三方 DTO 的驼峰凭据键不得绕过中央规则，事实型同前缀字段仍须保留。"""

    sanitized = sanitize_diagnostic_value(
        {
            "accessToken": "access-secret-invalid",
            "clientSecret": "client-secret-invalid",
            "serviceAPIKey": "provider-key-invalid",
            "privateKey": "private-material-invalid",
            "secretKey": "signing-material-invalid",
            "authorizationHeader": "Token opaque-auth-value",
            "tokenCount": 128,
            "credentialFile": "/run/secrets/provider",
        }
    )

    assert sanitized == {
        "accessToken": DIAGNOSTIC_REDACTED_TEXT,
        "clientSecret": DIAGNOSTIC_REDACTED_TEXT,
        "serviceAPIKey": DIAGNOSTIC_REDACTED_TEXT,
        "privateKey": DIAGNOSTIC_REDACTED_TEXT,
        "secretKey": DIAGNOSTIC_REDACTED_TEXT,
        "authorizationHeader": DIAGNOSTIC_REDACTED_TEXT,
        "tokenCount": 128,
        "credentialFile": "/run/secrets/provider",
    }


def test_sanitizer_redacts_standard_case_jwt_without_touching_surrounding_text() -> None:
    """标准 ``eyJ`` 大小写的 JWT 不得绕过文本规则，标签和异常上下文仍完整保留。"""

    jwt = ".".join(("eyJ" + "a" * 12, "b" * 12, "c" * 12))

    assert sanitize_diagnostic_text(f"provider response contained JWT {jwt} at /v1/chat") == (
        "provider response contained JWT <已脱敏> at /v1/chat"
    )


def test_sanitizer_serializes_pydantic_dataclass_and_non_utf8_bytes() -> None:
    """公共转换器支持计划约定的 DTO 形态，并以完整 Base64 保存非法 UTF-8。"""

    value = _DiagnosticModel(
        model_name="qwen3:32b",
        nested=_NestedDiagnostic(path="/srv/material.txt", access_token="runtime-secret-invalid"),
    )

    assert sanitize_diagnostic_value(value) == {
        "model_name": "qwen3:32b",
        "nested": {
            "path": "/srv/material.txt",
            "access_token": DIAGNOSTIC_REDACTED_TEXT,
        },
    }
    assert sanitize_diagnostic_value(b"\xff\x00\xfe") == {
        "encoding": "base64",
        "data": "/wD+",
        "byte_count": 3,
    }


@pytest.mark.parametrize(
    ("cause_type", "error_number"),
    ((ValueError, None), (PermissionError, 13), (socket.gaierror, -2)),
    ids=("ordinary", "positive_errno", "negative_errno"),
)
def test_exception_diagnostic_keeps_type_cause_location_without_text(
    cause_type: type[Exception], error_number: int | None,
) -> None:
    """异常链保留限定类型和原因位置，消息与源代码行不进入诊断。"""

    try:
        try:
            message = "Authori" + "zation: Bearer top-secret-token"
            raise cause_type(message) if error_number is None else cause_type(error_number, message)
        except Exception as cause:
            raise RuntimeError("provider https://10.0.0.8/v1 failed") from cause
    except RuntimeError as exception:
        diagnostic = exception_diagnostic_from_exception(exception)

    assert diagnostic.exception_type == "builtins.RuntimeError"
    assert diagnostic.message == "exception_details_withheld"
    causes = json.loads(diagnostic.traceback)["causes"]
    assert [item["exception_type"] for item in causes] == ["RuntimeError", cause_type.__name__]
    assert causes[1].get("errno") == (13 if cause_type is PermissionError else None)
    assert all(
        item["function"] == "test_exception_diagnostic_keeps_type_cause_location_without_text" for item in causes
    )
    assert "https://" not in diagnostic.traceback
    assert "top-secret-token" not in diagnostic.traceback


@pytest.mark.parametrize("as_bytes", (False, True), ids=("structured", "wire-bytes"))
@pytest.mark.parametrize(
    ("event_name", "status"),
    (("upstream.http.request", "started"), ("upstream.http.response", "success")),
    ids=("request", "response"),
)
def test_diagnostic_emitter_excludes_nested_body_and_headers(
    diagnostic_log_stream: io.StringIO,
    as_bytes: bool,
    event_name: str,
    status: str,
) -> None:
    """stdout 同时拒绝结构化及传输字节形式的正文，保留实际计数与关联。"""

    stream = diagnostic_log_stream

    body = {"material": "完整业务材料", "password": "wire-password-invalid"}
    result = diagnostic_observability.emit_diagnostic(
        DiagnosticEvent(
            event_name=event_name,
            trace_id="trace-diagnostic",
            operation_id="recognition-adapter",
            status=status,
            context={
                "url": "https://recognition.internal/v1",
                "headers": [["Authorization", "Bearer top-secret-token"]],
                "body": json.dumps(body, ensure_ascii=False).encode("utf-8") if as_bytes else body,
                "body_bytes": 37,
            },
        )
    )

    assert result is ObservabilityEmitResult.ACCEPTED
    payload = json.loads(stream.getvalue())
    assert payload["event_name"] == event_name
    assert payload["status"] == status
    assert payload["trace_id"] == "trace-diagnostic"
    assert payload["operation_id"] == "recognition-adapter"
    assert payload["context"] == {"body_bytes": 37}
    assert "完整业务材料" not in stream.getvalue()
    assert "top-secret-token" not in stream.getvalue()
    assert "wire-password-invalid" not in stream.getvalue()
    assert stream.getvalue().index('"trace_id"') < stream.getvalue().index('"context"')


def test_execution_correlation_survives_safe_application_log_projection(diagnostic_log_stream: io.StringIO) -> None:
    """执行上下文经真实脱敏 formatter 和宿主投影保留，任意正文仍被丢弃。"""
    correlation = ExecutionCorrelation("trc_original", "task_business", 2, "step_business")
    with bind_execution_correlation(correlation):
        result = diagnostic_observability.emit_diagnostic(DiagnosticEvent(
            event_name="upstream.http.response", trace_id=correlation.trace_id,
            operation_id="op_provider", status="success",
            context={"invocation_ref": "minv_" + "a" * 32, "body": "private model body"},
        ))
    assert result is ObservabilityEmitResult.ACCEPTED
    encoded = diagnostic_log_stream.getvalue()
    projected = project_runtime_log_message_v1(encoded)
    assert projected["agent_task_ref"] == correlation.agent_task_ref
    assert projected["round_number"] == 2 and projected["step_ref"] == correlation.step_ref
    assert projected["invocation_ref"] == "minv_" + "a" * 32
    assert "private model body" not in encoded


@pytest.mark.parametrize(("authorization_space_ref", "expected_reference"), [
    pytest.param("A" * 43, "A" * 43, id="canonical-digest"),
    pytest.param("sk-" + "A" * 40, None, id="credential-shaped-digest"),
    pytest.param(DIAGNOSTIC_REDACTED_TEXT, None, id="marker-is-not-digest"),
])
def test_diagnostic_emitter_does_not_traverse_unused_payload(
    diagnostic_log_stream: io.StringIO,
    authorization_space_ref: str,
    expected_reference: str | None,
) -> None:
    """只保留有界元数据和规范摘要；不可序列化的丢弃载荷不被遍历。"""

    stream = diagnostic_log_stream
    assert is_canonical_base64url_32(authorization_space_ref) is (
        authorization_space_ref != DIAGNOSTIC_REDACTED_TEXT
    )
    bounded_host = "h" * (256 - len(DIAGNOSTIC_REDACTED_TEXT)) + DIAGNOSTIC_REDACTED_TEXT
    class PrivatePayload:
        def __str__(self) -> str:
            raise AssertionError("不得访问丢弃的正文")

    result = diagnostic_observability.emit_diagnostic(
        DiagnosticEvent(
            event_name="recognition.adapter.response",
            trace_id="trace-single-pass",
            operation_id="recognition.single-pass",
            status="success",
            context={
                "payload": PrivatePayload(), "body_bytes": 2097152,
                "host": bounded_host, "sni": bounded_host + "h", "module": "任意中文", "adapter_ref": "unsafe ref",
                "reason": "h" * 245 + "/password=x",
                "authorization_space_ref": authorization_space_ref,
            },
        )
    )

    assert result is ObservabilityEmitResult.ACCEPTED
    expected = {"body_bytes": 2097152, "host": bounded_host}
    if expected_reference is not None:
        expected["authorization_space_ref"] = expected_reference
    assert json.loads(stream.getvalue())["context"] == expected


def test_text_sanitizer_preserves_authorization_label_and_scheme() -> None:
    """自由文本只替换凭据片段，不丢失认证失败上下文。"""

    alphabetic_fixture = "a" * 16
    assert sanitize_diagnostic_text(f"Authorization: Bearer {alphabetic_fixture} status=401") == (
        "Authorization: Bearer <已脱敏> status=401"
    )
    assert sanitize_diagnostic_text("{'proxyAuthorization': 'Basic synthetic-token'}") == (
        "{'proxyAuthorization': 'Basic <已脱敏>'}"
    )
    raw_authorization = "Authori" + "zation: opaque-auth-value status=401"
    assert sanitize_diagnostic_text(raw_authorization) == ("Authorization: <已脱敏> status=401")
    proxy_value = "proxy-authori" + "zation=Token opaque-auth-value status=407"
    assert sanitize_diagnostic_text(proxy_value) == ("proxy-authorization=Token <已脱敏> status=407")
    assert sanitize_diagnostic_text("provider rejected Basic dTpw") == "provider rejected Basic <已脱敏>"
    assert sanitize_diagnostic_text("provider rejected Bearer a1-b") == "provider rejected Bearer <已脱敏>"
    assert sanitize_diagnostic_text("provider rejected Bearer shorttoken") == ("provider rejected Bearer <已脱敏>")


def test_text_sanitizer_redacts_complete_quoted_values_and_private_key_blocks() -> None:
    """带空格的引号值与多行私钥不得只遮首段或完全漏出。"""

    assignment = "password" + '="correct horse battery staple" status=failed'
    private_key_begin = "-----BEGIN " + "PRIVATE KEY-----"
    private_key_end = "-----END " + "PRIVATE KEY-----"
    source = f"{assignment}\n" f"{private_key_begin}\nabcDEF123+/=\n{private_key_end}"

    sanitized = sanitize_diagnostic_text(source)

    assert 'password="<已脱敏>" status=failed' in sanitized
    assert f"{private_key_begin}\n<已脱敏>\n{private_key_end}" in sanitized
    assert "horse battery" not in sanitized
    assert "abcDEF123" not in sanitized

    pgp_begin = "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----"
    pgp_end = "-----END PGP " + "PRIVATE KEY BLOCK-----"
    pgp_sanitized = sanitize_diagnostic_text(f"{pgp_begin}\nprivate-material\n{pgp_end}")
    assert pgp_sanitized == f"{pgp_begin}\n<已脱敏>\n{pgp_end}"


@pytest.mark.parametrize(
    "begin_marker",
    (
        "-----BEGIN " + "PRIVATE KEY-----",
        "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----",
    ),
)
def test_text_sanitizer_redacts_unterminated_private_key_block(begin_marker: str) -> None:
    """采集到一半的私钥块必须清理到文本末尾，不能依赖 END 标记才识别。"""

    sanitized = sanitize_diagnostic_text(f"prefix\n{begin_marker}\nprivate-material-invalid")

    assert sanitized == f"prefix\n{begin_marker}\n<已脱敏>\n"
    assert "private-material-invalid" not in sanitized


def test_text_sanitizer_handles_camel_assignments_and_preserves_auth_business_phrases() -> None:
    """驼峰赋值与查询凭据须替换，普通 Bearer/Basic 业务原文不得因单词长度误伤。"""

    source = (
        "myAccessToken=access-secret-invalid "
        "url=https://provider.test/v1?clientSecret=query-secret-invalid; "
        "basic authentication is enabled; bearer securities are held"
    )

    assert sanitize_diagnostic_text(source) == (
        "myAccessToken=<已脱敏> "
        "url=https://provider.test/v1?clientSecret=<已脱敏>; "
        "basic authentication is enabled; bearer securities are held"
    )

    query = "https://provider.test/v1?private" "Key=private-material&secret" "Key=secret-material&item=full"
    assert sanitize_diagnostic_text(query) == (
        "https://provider.test/v1?privateKey=<已脱敏>&secretKey=<已脱敏>&item=full"
    )


def test_text_sanitizer_redacts_unlabelled_known_provider_key() -> None:
    """异常文本中的已知 provider key 即使没有赋值标签也不得原值输出。"""

    provider_key = "ghp_" + "A" * 36

    sanitized = sanitize_diagnostic_text(f"provider rejected {provider_key}")

    assert sanitized == "provider rejected <已脱敏>"

    google_key = "AI" + "za" + "A" * 35
    aws_key = "AK" + "IA" + "A1" * 8
    assert sanitize_diagnostic_text(f"provider rejected {google_key} and {aws_key}") == (
        "provider rejected <已脱敏> and <已脱敏>"
    )


def test_text_sanitizer_redacts_url_password_without_username() -> None:
    """URL userinfo 即使用户名为空，也只能保留结构而不能泄露连接密码。"""

    assert sanitize_diagnostic_text("redis://:cache-password-invalid@cache.internal/0") == (
        "redis://:<已脱敏>@cache.internal/0"
    )


def test_sanitizer_distinguishes_header_pairs_from_business_pairs() -> None:
    """只有父字段承担 Header 职责时才按二元组首项判断凭据键。"""

    sanitized = sanitize_diagnostic_value(
        {
            "choices": [["token", "业务选项正文"], ["path", "/srv/a"]],
            "response_headers": [["Authorization", "Bearer live-token-123456"]],
            "providerResponseHeaders": [["Set-Cookie", "session=live-cookie-invalid"]],
        }
    )

    assert sanitized == {
        "choices": [["token", "业务选项正文"], ["path", "/srv/a"]],
        "response_headers": [["Authorization", DIAGNOSTIC_REDACTED_TEXT]],
        "providerResponseHeaders": [["Set-Cookie", DIAGNOSTIC_REDACTED_TEXT]],
    }


def test_sanitizer_preserves_non_string_mapping_keys_without_collision_and_normalizes_non_finite_float() -> None:
    """诊断转换不能因 JSON 键字符串化而丢值，也不能生成非标准 NaN/Infinity。"""

    sanitized = sanitize_diagnostic_value(
        {
            "mapping": {1: "整数键", "1": "字符串键"},
            "values": [float("nan"), float("inf"), float("-inf")],
        }
    )

    assert sanitized == {
        "mapping": {
            "encoding": "mapping_entries",
            "entries": [[1, "整数键"], ["1", "字符串键"]],
        },
        "values": ["NaN", "Infinity", "-Infinity"],
    }
    json.dumps(sanitized, ensure_ascii=False, allow_nan=False)


def test_non_utf8_base64_keeps_all_non_credentials_and_removes_embedded_credential() -> None:
    """非法 UTF-8 仍完整 Base64 表示，但可恢复的 ASCII 凭据片段必须先由中央规则替换。"""

    credential = b"password" + b"=actual-secret"
    source = b"prefix " + credential + b"\xff suffix"
    sanitized = sanitize_diagnostic_value(source)

    assert isinstance(sanitized, dict)
    assert sanitized["encoding"] == "base64"
    assert sanitized["byte_count"] == len(source)
    assert sanitized["credentials_redacted"] is True
    decoded = base64.b64decode(str(sanitized["data"]))
    assert b"prefix password=" in decoded
    assert b"actual-secret" not in decoded
    assert b" suffix" in decoded


@pytest.mark.parametrize(
    ("field_name", "size_bytes"),
    (
        ("request_body", 256 * 1024),
        ("provider_response", 1024 * 1024),
        ("recognition_response", 2 * 1024 * 1024),
    ),
)
def test_sanitizer_keeps_complete_transport_limited_payloads(
    field_name: str,
    size_bytes: int,
) -> None:
    """请求、模型和 Recognition 现有传输限额内的正文不另行截断。"""

    payload = "x" * size_bytes

    sanitized = sanitize_diagnostic_value({field_name: payload})

    assert isinstance(sanitized, dict)
    assert sanitized[field_name] == payload


def test_sanitizer_marks_pathological_nesting_without_recursion_failure() -> None:
    """病理嵌套使用固定节点标记收口，不能触发递归崩溃或影响外层事实。"""

    nested: object = "leaf"
    for _index in range(200):
        nested = [nested]

    sanitized = sanitize_diagnostic_value({"object_id": "obj_deep", "payload": nested})

    assert isinstance(sanitized, dict)
    assert sanitized["object_id"] == "obj_deep"
    assert "<嵌套深度超限>" in repr(sanitized["payload"])


@pytest.mark.parametrize("as_bytes", (False, True), ids=("text", "bytes"))
@pytest.mark.parametrize(
    "source",
    (
        '{"password": "first-secret", "password": "second-secret", "count": 7}',
        '{"accessToken": {"nested": "first-secret"}, "value": "业务原文"}',
        '{"pass\\u0077ord": ["first-secret", "second-secret"], "token_count": 7}',
        '{"password": "first-secret',
        '{"password": 123first-secret, "count": 7}',
        '{"password": nullfirst-secret}',
    ),
    ids=("duplicate", "object", "escaped-key", "incomplete", "invalid-number", "invalid-null"),
)
def test_raw_json_diagnostics_redact_credential_values_without_losing_context(
    source: str,
    as_bytes: bool,
) -> None:
    """原始 HTTP JSON 的凭据字段与结构化对象使用同一键分类，不丢重复键或非敏感原文。

    参数:
        source（str）表示包含完整、重复、转义或未完整接收字段的合成 JSON 正文。
        as_bytes（bool）表示按诊断字符串还是实际传输字节进入中央转换器。
    """

    sanitized = sanitize_diagnostic_value(source.encode("utf-8") if as_bytes else source)
    assert isinstance(sanitized, str)
    assert "first-secret" not in sanitized
    assert "second-secret" not in sanitized
    assert sanitize_diagnostic_value(sanitized) == sanitized
    try:
        json.loads(source)
    except ValueError:
        assert sanitized == "<已脱敏:json_payload_invalid>"
        return
    assert DIAGNOSTIC_REDACTED_TEXT in sanitized
    if source.count('"password"') == 2:
        assert sanitized.count('"password"') == 2
        assert ', "count": 7}' in sanitized
    if "业务原文" in source:
        assert '"value": "业务原文"' in sanitized
    if "token_count" in source:
        assert '"token_count": 7' in sanitized


@pytest.mark.parametrize("path_type", (PurePosixPath, PureWindowsPath))
def test_path_diagnostic_uses_the_same_credential_redaction_as_text(
    path_type: type[PurePosixPath] | type[PureWindowsPath],
) -> None:
    """路径值转换为字符串之后不得绕过凭据片段规则；普通路径仍原样保留。"""

    source = path_type("runtime/password=synthetic-path-secret")
    assert sanitize_diagnostic_value(source) == sanitize_diagnostic_text(str(source))
    assert "synthetic-path-secret" not in str(sanitize_diagnostic_value(source))
    ordinary = path_type("runtime/material.json")
    assert sanitize_diagnostic_value(ordinary) == str(ordinary)


def test_diagnostic_mapping_keys_are_redacted_without_collapsing_distinct_entries() -> None:
    """键本身含凭据时也要脱敏；投影后的键冲突沿用 entries 表示保全每条证据。"""

    source = {"password=synthetic-first-opaque": "first", "password=synthetic-second-opaque": "second"}
    sanitized = sanitize_diagnostic_value(source)
    assert sanitized == {
        "encoding": "mapping_entries",
        "entries": [
            ["password=<已脱敏>", "first"],
            ["password=<已脱敏>", "second"],
        ],
    }
    assert sanitize_diagnostic_value(sanitized) == sanitized
    assert sanitize_diagnostic_value({"password=synthetic-only-opaque": "value"}) == {"password=<已脱敏>": "value"}


@pytest.mark.parametrize("as_bytes", (False, True), ids=("text", "bytes"))
@pytest.mark.parametrize("content_kind", ("quoted", "embedded-json", "private-key", "plain"))
def test_raw_json_string_fields_share_decoded_text_redaction_without_corrupting_wire_json(
    as_bytes: bool,
    content_kind: str,
) -> None:
    """JSON 字符串字段先按解码文本脱敏，转义与普通正文保持合法且不被二次正则破坏。

    参数:
        as_bytes（bool）表示正文以 UTF-8 字节还是字符串进入中央转换器。
        content_kind（str）表示引号赋值、嵌套 JSON、私钥块或无需改写的普通正文对照。
    """

    content = {
        "quoted": 'password="synthetic-quoted-private-value with space" status=401',
        "embedded-json": '{"password":"embedded-private-value", "count":7}',
        "private-key": "-----BEGIN " + "PRIVATE KEY-----\nprivate-key-material\n-----END PRIVATE KEY-----",
        "plain": '业务原文 "quoted text" C:/runtime/input.json',
    }[content_kind]
    source = {"message": content, "token_count": 7}
    wire = json.dumps(source, ensure_ascii=False)
    sanitized = sanitize_diagnostic_value(wire.encode("utf-8") if as_bytes else wire)
    assert isinstance(sanitized, str)
    assert json.loads(sanitized) == sanitize_diagnostic_value(source)
    assert sanitize_diagnostic_value(sanitized) == sanitized
    if content_kind == "plain":
        assert sanitized == wire
    else:
        assert DIAGNOSTIC_REDACTED_TEXT in sanitized
        for credential in ("synthetic-quoted-private-value", "embedded-private-value", "private-key-material"):
            assert credential not in sanitized


def test_json_representations_share_header_and_string_responsibilities() -> None:
    """根字符串、数组字符串、映射键和 Header 在结构体、JSON 和字节间保持同一规则。"""

    marker = "representation-private-value"
    source = {
        "headers": [["Authorization", marker], ["X-Ref", "first"], ["X-Ref", "second"], None],
        "response_headers": json.dumps([["Set-Cookie", marker]]),
        "choices": [["token", "业务选项"]],
        "messages": [f'password="{marker}"', {f'password="{marker}"': "业务键值"}],
    }
    expected = sanitize_diagnostic_value(source)
    for root in (source, f'password="{marker}"', source["messages"]):
        wire = json.dumps(root, ensure_ascii=False)
        for value in (wire, wire.encode("utf-8")):
            sanitized = sanitize_diagnostic_value(value)
            assert isinstance(sanitized, str)
            assert json.loads(sanitized) == sanitize_diagnostic_value(root)
            assert marker not in sanitized
            assert sanitize_diagnostic_value(sanitized) == sanitized
    assert isinstance(expected, dict)
    assert expected["headers"] == [
        ["Authorization", DIAGNOSTIC_REDACTED_TEXT], ["X-Ref", "first"], ["X-Ref", "second"], None,
    ]
    assert json.loads(str(expected["response_headers"])) == [["Set-Cookie", DIAGNOSTIC_REDACTED_TEXT]]
    assert expected["choices"] == [["token", "业务选项"]]


@pytest.mark.parametrize("key", ("secret_value", "authentication", "serviceAPIKey", "token_count"))
def test_text_and_query_assignments_use_structured_credential_classification(key: str) -> None:
    """各表示共用键分类；凭据别名无遗漏，计数字段仍保留业务值。"""

    marker = "assignment-private-value"
    structured = sanitize_diagnostic_value({key: marker})
    assert isinstance(structured, dict)
    expected = structured[key]
    assert sanitize_diagnostic_text(f'{key}="{marker}" status=401') == f'{key}="{expected}" status=401'
    assert sanitize_diagnostic_text(f"https://provider.test/?{key}={marker}&count=2") == (
        f"https://provider.test/?{key}={expected}&count=2"
    )


def test_json_redaction_preserves_duplicate_members_and_exact_number_tokens() -> None:
    """重复键及脱敏后重名的键全部保留；超长整数、极小数、负零和溢出指数不经过浮点转换。"""

    number_tokens = ["1.2345678901234567890123456789", "1e400", "1e-4000", "-0", "9" * 5000]
    source = (
        '{"password=synthetic-first-private": 1, "password=synthetic-second-private": 2, "value": ['
        + ", ".join(number_tokens) + '], "value": 7, "pass\\u0077ord": "third-private"}'
    )
    result = sanitize_diagnostic_text(source)
    pairs = json.loads(result, object_pairs_hook=list, parse_int=str, parse_float=str)
    assert pairs == [
        ("password=<已脱敏>", "1"), ("password=<已脱敏>", "2"),
        ("value", number_tokens), ("value", "7"), ("password", DIAGNOSTIC_REDACTED_TEXT),
    ]
    assert "private" not in result
    assert sanitize_diagnostic_text(result) == result


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('password={"material":"synthetic-nested-private"} status=failed', 'password="<已脱敏>" status=failed'),
        ('password=["synthetic-nested-private"] status=failed', 'password="<已脱敏>" status=failed'),
        ('headers=[["Authorization","synthetic-nested-private"],["X-Ref","trace-123"]]',
         'headers=[["Authorization", "<已脱敏>"], ["X-Ref", "trace-123"]]'),
        ("message='password=synthetic-nested-private' status=failed", "message='password=<已脱敏>' status=failed"),
        ('error secret_value=synthetic-nested-private status=failed', 'error secret_value=<已脱敏> status=failed'),
        ('https://provider.test/?%70assword=synthetic-nested-private&token_count=7',
         'https://provider.test/?%70assword=<已脱敏>&token_count=7'),
        ('Authorization: Bearer "synthetic-nested-private" status=401', 'Authorization: Bearer <已脱敏> status=401'),
        ('Authorization: Digest username="user", response="synthetic-nested-private" status=401',
         'Authorization: Digest <已脱敏> status=401'),
    ],
    ids=("object", "array", "headers", "nested-text", "prefix", "query-key", "quoted-auth", "auth-parameters"),
)
def test_text_assignments_keep_field_responsibility_across_nested_representations(
    source: str, expected: str,
) -> None:
    """文本前缀、外层普通字段和序列化不能遮蔽凭据；JSON 赋值保留 Header 职责。"""

    assert sanitize_diagnostic_text(source) == expected
    assert sanitize_diagnostic_text(expected) == expected
    document = {"message": source, "token_count": 7}
    assert sanitize_diagnostic_value(document) == {"message": expected, "token_count": 7}
    for wire in (json.dumps(document), json.dumps(document).encode("utf-8")):
        sanitized = sanitize_diagnostic_value(wire)
        assert isinstance(sanitized, str)
        assert json.loads(sanitized) == sanitize_diagnostic_value(document)
        assert sanitize_diagnostic_text(sanitized) == sanitized


def test_json_failure_hides_payload_and_preserves_enclosing_event_evidence() -> None:
    """截断、畸形和解析容量超限只隐藏载荷，关联、状态、原字节数和完整性仍可排障。"""

    for body, reason in (
        (b'{"message":"malformed-private', "invalid"),
        (b'"unclosed leading quote {"password":"malformed-private"}', "invalid"),
        (("[" * 2000 + '"capacity-private"' + "]" * 2000).encode(), "capacity_exceeded"),
    ):
        source = {"trace_id": "trc_payload", "status": "failed", "body": body,
                  "body_bytes": len(body), "complete": False}
        result = sanitize_diagnostic_value(source)
        assert result == {**source, "body": f"<已脱敏:json_payload_{reason}>"}
        assert sanitize_diagnostic_value(result) == result


def test_embedded_json_preserves_surrounding_text_and_ordinary_braces() -> None:
    """嵌入对象按完整 JSON 处理；普通代码花括号、标签和文件路径保持排障意义。"""

    source = 'response={"headers":[["Authorization","embedded-private"]]} status=401'
    assert sanitize_diagnostic_text(source) == (
        'response={"headers": [["Authorization", "<已脱敏>"]]} status=401'
    )
    for plain in (
        "source: value={model_name} at /srv/provider.py; message contains [label]",
        "[2001:db8::1]:443", "https://[2001:db8::1]/v1", "[label]/materials.json",
    ):
        assert sanitize_diagnostic_text(plain) == plain


@pytest.mark.parametrize("representation", ("pairs", "mapping", "binary-parent"))
@pytest.mark.parametrize("binary_name", (False, True), ids=("text-name", "bytes-name"))
def test_header_credential_roles_survive_transport_key_encoding(
    representation: str, binary_name: bool,
) -> None:
    """字节和文本键使用同一凭据职责，重复 Header 不合并、业务二元组不误判。"""
    name = b"Authorization" if binary_name else "Authorization"
    marker = b"opaque_header_material"
    if representation == "mapping":
        source: object = {name: marker, "token_count": 7}
        expected: object = (
            {"encoding": "mapping_entries", "entries": [
                ["Authorization", DIAGNOSTIC_REDACTED_TEXT], ["token_count", 7],
            ]}
            if binary_name else {"Authorization": DIAGNOSTIC_REDACTED_TEXT, "token_count": 7}
        )
    else:
        pairs = [(name, marker), None, (b"X-Ref", b"first"), (b"X-Ref", b"second")]
        cleaned = [["Authorization", DIAGNOSTIC_REDACTED_TEXT], None, ["X-Ref", "first"], ["X-Ref", "second"]]
        if representation == "binary-parent":
            source = {b"response_headers": pairs}
            expected = {"encoding": "mapping_entries", "entries": [["response_headers", cleaned]]}
        else:
            source = {"response_headers": pairs, "choices": [(b"token", b"business-choice")]}
            expected = {"response_headers": cleaned, "choices": [["token", "business-choice"]]}
    result = sanitize_diagnostic_value(source)
    assert result == expected
    assert "opaque_header_material" not in repr(result)
    assert sanitize_diagnostic_value(result) == result


def test_non_ascii_key_bytes_do_not_become_a_different_header_name() -> None:
    """非法 ASCII 名称保留原字节，不用忽略错误或替换字符伪造有效 Header 身份。"""
    source = {"headers": [(b"authori\xffzation", b"ordinary-value"), (7, "ordinary-value")]}
    result = sanitize_diagnostic_value(source)
    assert result == {"headers": [
        [{"encoding": "base64", "data": base64.b64encode(b"authori\xffzation").decode("ascii"),
          "byte_count": 14}, "ordinary-value"],
        [7, "ordinary-value"],
    ]}


def test_raw_header_credentials_are_redacted_at_the_real_stdout_boundary(
    diagnostic_log_stream: io.StringIO,
) -> None:
    """通过真实发射和 JSON formatter 验证原始 Header，不能仅证明私有帮助函数行为。"""
    marker = b"opaque_header_material"
    result = diagnostic_observability.emit_diagnostic(DiagnosticEvent(
        event_name="upstream.http.response", trace_id="trc_raw_header", operation_id="op_raw_header",
        status="failed", context={"headers": [(b"Authorization", marker)], "body_bytes": 7},
    ))
    assert result is ObservabilityEmitResult.ACCEPTED
    text = diagnostic_log_stream.getvalue()
    assert "opaque_header_material" not in text
    payload = json.loads(text)
    assert payload["context"] == {"body_bytes": 7}
    assert (payload["trace_id"], payload["operation_id"], payload["status"]) == (
        "trc_raw_header", "op_raw_header", "failed",
    )
