"""中立 agent_contracts 稳定 DTO 单元测试。"""

import uuid
from dataclasses import fields, replace
from typing import Any, SupportsIndex

import pytest

from agent_contracts.foundation.configuration import parse_unique_text_items
from agent_contracts.foundation.references import (
    is_safe_trace_reference,
    is_structured_log_reference,
    is_wire_safe_reference,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from agent_contracts.observability.http import (
    HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS,
    HTTP_OBSERVED_METHOD_VALUES,
    STRUCTURED_LOG_CLOSED_STRING_VALUES,
    HttpDirection,
    HttpEdgeRouteClass,
    HttpEventStatus,
    HttpFailureStage,
    OperationKind,
    OperationStatus,
    http_access_event_name,
    is_valid_backend_http_event,
    is_valid_gateway_edge_http_event,
    is_valid_operation_lifecycle_event,
    operation_event_name,
)
from agent_contracts.release_identity import (
    APPLICATION_VERSION,
)
from agent_contracts.runtime.materials import (
    MaterialDomain,
    MaterialIntegrationBlockedError,
    MaterialIntegrationCheck,
    MaterialIntegrationReason,
    MaterialIntegrationStatus,
)
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderInvocationContext,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn
from agent_contracts.runtime.options import ImplementationOptions
from agent_contracts.runtime.readiness import validate_readiness_projection
from agent_contracts.tasks.models import TaskFinish

_MODEL_PROVIDER_INVOCATION = ModelProviderInvocationContext(
    "trc_contract",
    "minv_" + "a" * 32,
)
_MODEL_REQUEST_HASH = "mreqh_contract_unit"
_MODEL_CONFIG_REF = "model_config_contract"
_MODEL_PROVIDER_INPUT_HASH = "mpinh_contract_unit"


def test_http_observability_contract_derives_closed_sets_and_relations() -> None:
    """日志方法、职责、事件名及直接边缘状态必须来自同一不可变契约。"""

    assert {"GET", "PUT", "POST", "DELETE", "PATCH", "OPTIONS", "HEAD", "OTHER"} == HTTP_OBSERVED_METHOD_VALUES
    assert "operation_group" not in STRUCTURED_LOG_CLOSED_STRING_VALUES
    assert http_access_event_name(HttpDirection.SERVER, HttpEventStatus.STARTED) == ("http.server.request.started")
    assert {
        HttpEdgeRouteClass.ALLOWED_UNKNOWN.value: 404,
        HttpEdgeRouteClass.SOURCE_DENIED.value: 403,
    } == HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS
    gateway_event = {
        "level": "info",
        "logger": "caddy.access",
        "event_name": "http.edge.request.completed",
        "direction": "edge",
        "http_method": "POST",
        "route_class": "workbench",
        "status": "completed",
        "http_status": 202,
        "duration_ms": 12,
        "request_bytes": 17,
        "response_bytes": 23,
        "trace_id": "request:trace-contract",
    }
    assert is_valid_gateway_edge_http_event(gateway_event)
    assert not is_valid_gateway_edge_http_event({**gateway_event, "level": "warning"})
    assert not is_valid_gateway_edge_http_event(
        {
            **gateway_event,
            "route_class": "source_denied",
            "http_status": 403,
        }
    )
    completed_event = {
        "application_version": APPLICATION_VERSION,
        "event_name": "http.server.request.completed",
        "direction": "server",
        "trace_id": "trace_contract_relation",
        "span_id": "spn_contract_relation",
        "surface_class": "workbench",
        "http_method": "GET",
        "status": "failed",
        "http_status": 500,
        "failure_stage": "application",
        "request_bytes": 0,
        "request_body_complete": True,
        "response_bytes": 0,
        "response_body_complete": True,
        "response_media": "json",
    }
    assert is_valid_backend_http_event(completed_event)
    assert is_valid_backend_http_event({**completed_event, "level": "error"})
    assert not is_valid_backend_http_event({**completed_event, "level": "info"})
    assert not is_valid_backend_http_event({**completed_event, "event_name": "http.server.request.started"})
    success_event = {key: value for key, value in completed_event.items() if key != "failure_stage"}
    success_event["status"] = "success"
    success_event["http_status"] = 200
    assert is_valid_backend_http_event(success_event)
    assert not is_valid_backend_http_event({**success_event, "response_media": "unknown"})
    rejected_event = {
        **completed_event,
        "status": "rejected",
        "http_status": 400,
        "error_code": "REQUEST_FIELD_INVALID",
        "failure_stage": "request_validation",
    }
    assert is_valid_backend_http_event(rejected_event)
    assert not is_valid_backend_http_event(
        {
            **rejected_event,
            "failure_stage": "unhandled_exception",
        }
    )
    assert is_valid_backend_http_event({**completed_event, "exception_type": "builtins.RuntimeError"})
    assert is_valid_backend_http_event(
        {
            **rejected_event,
            "status": "failed",
            "response_media": "other",
            "failure_stage": "protocol_contract",
            "failure_reason": "unexpected_response_media",
        }
    )
    assert not is_valid_backend_http_event({**success_event, "http_status": 404})
    assert not is_valid_backend_http_event({**success_event, "http_status": 503})
    assert not is_valid_backend_http_event({**success_event, "operation_id": "untrusted"})
    assert not is_valid_backend_http_event({**success_event, "operation_group": "conversation"})
    assert not is_valid_backend_http_event({**success_event, "http_method": "unknown"})
    assert not is_valid_backend_http_event(
        {
            **completed_event,
            "status": "rejected",
            "http_status": 200,
        }
    )
    assert not is_valid_backend_http_event(
        {
            **completed_event,
            "status": "rejected",
            "http_status": 404, "failure_stage": "audit_persistence",
        }
    )
    rejected_event = {
        **completed_event,
        "status": "rejected",
        "http_status": 400,
        "failure_stage": "request_validation",
        "error_code": "REQUEST_FIELD_INVALID",
    }
    assert is_valid_backend_http_event(rejected_event)
    assert not is_valid_backend_http_event({**rejected_event, "failure_stage": "unknown"})
    disconnected_event = {
        **completed_event,
        "status": "disconnected",
        "failure_stage": "response_stream",
        "failure_reason": "client_disconnected",
        "response_body_complete": False,
    }
    assert is_valid_backend_http_event(disconnected_event)
    assert is_valid_backend_http_event({**disconnected_event, "response_body_complete": True})
    assert not is_valid_backend_http_event(
        {
            **completed_event,
            "status": "disconnected",
            "failure_stage": "routing",
            "failure_reason": "client_disconnected",
        }
    )
    assert not is_valid_backend_http_event({**success_event, "direction": "client"})
    malformed_values: tuple[object, ...] = ([], {})
    for malformed_value in malformed_values:
        assert not is_valid_backend_http_event({**completed_event, "failure_stage": malformed_value})
        unknown_surface_event = {
            key: value for key, value in completed_event.items() if key not in {"operation_id", "operation_group"}
        }
        assert not is_valid_backend_http_event(
            {
                **unknown_surface_event,
                "surface_class": malformed_value,
            }
        )
    assert not is_valid_backend_http_event({"direction": "server", "status": "success"})
    with pytest.raises(TypeError):
        # 负向类型测试：故意写入只读网关状态关系以验证中央契约不可变
        HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS[HttpEdgeRouteClass.SOURCE_DENIED.value] = 200  # type: ignore[index]
    with pytest.raises(ValueError, match="edge"):
        http_access_event_name(HttpDirection.EDGE, HttpEventStatus.STARTED)


def test_operation_lifecycle_contract_closes_identity_status_and_terminal_fields() -> None:
    """非 HTTP 操作事件名、状态、引用和失败字段必须表达同一个生命周期事实。"""

    started = {
        "event_name": operation_event_name(OperationKind.MODEL_GENERATION, OperationStatus.STARTED),
        "trace_id": "trc_operation_contract",
        "span_id": f"spn_{'1' * 32}",
        "parent_span_id": f"spn_{'2' * 32}",
        "operation_kind": OperationKind.MODEL_GENERATION.value,
        "status": OperationStatus.STARTED.value,
        "conversation_ref": f"conv_{'3' * 32}",
        "model_role": "conversation_chat",
    }
    assert is_valid_operation_lifecycle_event(started)
    assert not is_valid_operation_lifecycle_event({**started, "event_name": "model.generation.completed"})
    assert not is_valid_operation_lifecycle_event({**started, "attempt_count": 1})
    assert not is_valid_operation_lifecycle_event({**started, "conversation_ref": "conv_public_text"})

    completed = {
        **started,
        "event_name": operation_event_name(OperationKind.MODEL_GENERATION, OperationStatus.FAILED),
        "status": OperationStatus.FAILED.value,
        "failure_stage": HttpFailureStage.UPSTREAM_BOUNDARY.value,
        "failure_reason": "upstream_failed",
        "attempt_count": 1,
        "upstream_reason": "upstream_http_error",
        "upstream_http_status": 503,
        "duration_ms": 12,
    }
    assert is_valid_operation_lifecycle_event(completed)
    assert is_valid_operation_lifecycle_event(
        {key: value for key, value in completed.items() if key != "attempt_count"}
    )
    assert not is_valid_operation_lifecycle_event({**completed, "attempt_count": 2})
    assert not is_valid_operation_lifecycle_event({**completed, "upstream_http_status": 99})
    assert not is_valid_operation_lifecycle_event({**completed, "failure_reason": "free_form_failure"})
    assert not is_valid_operation_lifecycle_event({**completed, "level": "warning"})
    assert not is_valid_operation_lifecycle_event(
        {key: value for key, value in completed.items() if key != "failure_reason"}
    )
    model_isolated = {
        "event_name": operation_event_name(
            OperationKind.MODEL_GENERATION,
            OperationStatus.DEGRADED,
        ),
        "trace_id": "trc_model_isolated_contract",
        "span_id": f"spn_{'6' * 32}",
        "operation_kind": OperationKind.MODEL_GENERATION.value,
        "status": OperationStatus.DEGRADED.value,
        "failure_stage": HttpFailureStage.APPLICATION.value,
        "failure_reason": "call_isolated",
        "attempt_count": 0,
        "outcome_reason": "upstream_unavailable",
    }
    assert is_valid_operation_lifecycle_event(model_isolated)
    assert not is_valid_operation_lifecycle_event({**model_isolated, "attempt_count": 2})


def test_trace_reference_contract_rejects_credential_shaped_safe_refs() -> None:
    """Trace 的 ASCII 形式合法性不得绕过凭据形态安全语义。"""

    assert is_safe_trace_reference("trc_contract_safe")
    for unsafe_trace in (
        "aiat_" + "A" * 43,
        "j2ai_" + "B" * 16,
        ".".join(("eyJabcdefghijk", "eyJabcdefghijk", "eyJabcdefghijk")),
        "sk-" + "C" * 20,
        "127.0.0.1",
        "token:synthetic-test-credential-token-invalid",
    ):
        assert is_wire_safe_reference(unsafe_trace)
        assert not is_safe_trace_reference(unsafe_trace)
        assert not is_valid_operation_lifecycle_event(
            {
                "event_name": operation_event_name(
                    OperationKind.MODEL_GENERATION,
                    OperationStatus.STARTED,
                ),
                "trace_id": unsafe_trace,
                "span_id": f"spn_{'1' * 32}",
                "operation_kind": OperationKind.MODEL_GENERATION.value,
                "status": OperationStatus.STARTED.value,
            }
        )
        assert not is_valid_backend_http_event(
            {
                "application_version": APPLICATION_VERSION,
                "event_name": "http.server.request.started",
                "direction": "server",
                "trace_id": unsafe_trace,
                "span_id": "spn_contract_relation",
                "operation_id": "businessAiReadHealth",
                "operation_group": "health",
                "http_method": "GET",
                "status": "started",
            }
        )


def test_unique_text_items_have_one_provider_neutral_shape_contract() -> None:
    """模型与 Recognition 共用的文本集合契约必须稳定去空白并拒绝空项和重复项。"""

    assert parse_unique_text_items(" alpha, beta ", "targets") == ("alpha", "beta")
    assert parse_unique_text_items(["alpha", "beta"], "targets") == ("alpha", "beta")
    assert parse_unique_text_items(None, "targets") == ()
    with pytest.raises(ValueError, match="空条目"):
        parse_unique_text_items("alpha,", "targets")
    with pytest.raises(ValueError, match="重复"):
        parse_unique_text_items(("alpha", "alpha"), "targets")


def test_implementation_options_are_canonical_immutable_and_value_redacted() -> None:
    """实现扩展参数应排序冻结且不在 repr 回显值，供不同注册表共享同一中立输入。"""

    options = ImplementationOptions.parse("region=cn-test-1;queue=recognition_jobs")

    assert tuple(options) == ("queue", "region")
    assert options["queue"] == "recognition_jobs"
    assert dict(options) == {"queue": "recognition_jobs", "region": "cn-test-1"}
    assert "recognition_jobs" not in repr(options)
    options.require_known_keys(
        frozenset({"queue", "region"}),
        implementation_ref="custom_queue_v1",
    )


@pytest.mark.parametrize(
    "raw_value",
    (
        "missing_separator",
        "region=one;region=two",
        "Upper=value",
        "region=",
        "region=value\nnext",
        {"region": "value;next=other"},
    ),
)
def test_implementation_options_reject_ambiguous_or_unsafe_text(raw_value: object) -> None:
    """错误分隔、重复 key、非法 key、空 value 和控制字符不得进入具体 compiler。"""

    with pytest.raises(ValueError):
        ImplementationOptions.parse(raw_value)


def test_implementation_options_fail_closed_for_undeclared_keys_without_value_echo() -> None:
    """注册项未声明的 key 必须在 compiler 前拒绝，异常只能定位 key，不能回显部署值。"""

    options = ImplementationOptions.parse("region=sensitive-target-value")

    with pytest.raises(ValueError, match="region") as error:
        options.require_known_keys(frozenset(), implementation_ref="custom_provider_v1")
    assert "sensitive-target-value" not in str(error.value)


@pytest.mark.parametrize(
    "sensitive_key",
    (
        "api_key",
        "apikey",
        "auth",
        "access_token",
        "cookie",
        "client_secret",
        "credential_file",
        "private_key",
        "authorization_value",
        "accesskey",
        "clientsecret",
        "privatekey",
        "authvalue",
        "bearervalue",
        "sessionid",
        "passwordhash",
    ),
)
def test_implementation_options_cannot_be_registered_as_a_secret_channel(sensitive_key: str) -> None:
    """凭证语义 key 在配置值和注册声明两侧都必须失败，Secret 只能来自受控文件。"""

    with pytest.raises(ValueError, match="Secret"):
        ImplementationOptions.parse({sensitive_key: "not-exposed"})
    with pytest.raises(ValueError, match="allowlist"):
        ImplementationOptions().require_known_keys(
            frozenset({sensitive_key}),
            implementation_ref="custom_provider_v1",
        )


def test_wire_safe_reference_shape_is_ascii_bounded_and_shared() -> None:
    """中立 SafeRef 真源必须拒绝 Unicode、波浪号及超过字段上限的值。"""

    assert is_wire_safe_reference("a:b-c_d.e")
    assert is_wire_safe_reference("a" * 128, maximum=128)
    assert not is_wire_safe_reference("用户")
    assert not is_wire_safe_reference("a~b")
    assert not is_wire_safe_reference(".hidden")
    assert not is_wire_safe_reference("a" * 129, maximum=128)
    assert is_structured_log_reference("conversation_ref", f"conv_{'a' * 32}")
    assert is_structured_log_reference("execution_ref", f"worker_{'A' * 22}")
    assert is_structured_log_reference("snapshot_ref", f"ctxs_{'b' * 32}")
    assert not is_structured_log_reference("conversation_ref", "conversation_public_name")
    assert not is_structured_log_reference("idempotency_ref", "raw-idempotency-key")
    with pytest.raises(ValueError, match="上限"):
        is_wire_safe_reference("a", maximum=257)


def test_readiness_projection_rejects_inconsistent_checks() -> None:
    """就绪状态须与逐项检查相符。"""
    projection = {
        "status": "degraded",
        "checks": [
            {
                "check_ref": "optional_provider",
                "status": "degraded",
                "required": False,
                "reason_code": "provider_unavailable",
            }
        ],
    }
    assert validate_readiness_projection(projection) == projection
    with pytest.raises(ValueError):
        validate_readiness_projection({"status": "ready", "checks": []})
    with pytest.raises(ValueError):
        validate_readiness_projection({**projection, "status": "ready"})


def test_material_contract_is_framework_neutral_and_immutable() -> None:
    """材料判定应只通过不可变中立 DTO 跨边界。"""

    material_check = MaterialIntegrationCheck(
        status=MaterialIntegrationStatus.ALLOWED,
        reason_code=MaterialIntegrationReason.ALLOWED,
        required_domains=(MaterialDomain.MODEL_SERVICE,),
        blocked_domains=(),
    )

    assert material_check.allowed is True


@pytest.mark.parametrize(
    ("status", "reason", "required", "blocked"),
    (
        (
            MaterialIntegrationStatus.ALLOWED,
            MaterialIntegrationReason.DOMAIN_NOT_READY,
            (MaterialDomain.MODEL_SERVICE,),
            (),
        ),
        (
            MaterialIntegrationStatus.BLOCKED,
            MaterialIntegrationReason.ALLOWED,
            (MaterialDomain.MODEL_SERVICE,),
            (MaterialDomain.MODEL_SERVICE,),
        ),
        (
            MaterialIntegrationStatus.BLOCKED,
            MaterialIntegrationReason.DOMAIN_NOT_READY,
            (MaterialDomain.MODEL_SERVICE,),
            (),
        ),
        (
            MaterialIntegrationStatus.BLOCKED,
            MaterialIntegrationReason.DOMAIN_NOT_READY,
            (MaterialDomain.MODEL_SERVICE,),
            (MaterialDomain.MODEL_SERVICE, MaterialDomain.MODEL_SERVICE),
        ),
    ),
)
def test_material_check_rejects_inconsistent_status_reason_and_domains(
    status: MaterialIntegrationStatus,
    reason: MaterialIntegrationReason,
    required: tuple[MaterialDomain, ...],
    blocked: tuple[MaterialDomain, ...],
) -> None:
    """中立材料摘要不得表达允许/阻断状态、原因与材料域相互矛盾的组合。"""

    with pytest.raises(ValueError):
        MaterialIntegrationCheck(
            status=status,
            reason_code=reason,
            required_domains=required,
            blocked_domains=blocked,
        )


def test_material_blocked_error_is_neutral_and_rejects_allowed_check() -> None:
    """具体门禁与 adapter 共享同一脱敏异常，且不得把允许摘要伪装为阻断。"""

    allowed = MaterialIntegrationCheck(
        status=MaterialIntegrationStatus.ALLOWED,
        reason_code=MaterialIntegrationReason.ALLOWED,
        required_domains=(MaterialDomain.MODEL_SERVICE,),
        blocked_domains=(),
    )

    with pytest.raises(ValueError):
        MaterialIntegrationBlockedError(allowed)


def test_task_decision_does_not_expose_provider_implementation_identity() -> None:
    """任务决定只公开中立执行事实，不得携带 provider 或 adapter 实现身份。"""

    assert "adapter_ref" not in {item.name for item in fields(TaskFinish)}


def test_model_provider_contract_is_protocol_neutral_and_requires_versioned_adapter() -> None:
    """提供方 DTO 保留完整中立轮次和版本化 adapter，不认识具体实现名称。"""
    native_request = ModelRequest(trace_id=_MODEL_PROVIDER_INVOCATION.trace_id, messages=(
        ModelMessage(role=MessageRole.SYSTEM, content_text="检查状态并解释结果。"),
        ModelMessage(role=MessageRole.USER, content_text="检查当前状态")))
    request = ModelProviderRequest(temperature=0.0, request_hash=_MODEL_REQUEST_HASH,
        model_config_ref=_MODEL_CONFIG_REF, invocation=_MODEL_PROVIDER_INVOCATION,
        native_request=native_request)
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text='{"status":"ok"}'))
    response = ModelProviderResponse(output_text=turn.message.content_text,
        request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
        finish_reason=ModelFinishReason.STOP, adapter_ref="custom_http_v1", native_turn=turn)
    assert request.native_request is native_request
    assert tuple(message.role for message in request.native_request.messages) == (MessageRole.SYSTEM, MessageRole.USER)
    assert response.native_turn is turn
    assert response.adapter_ref == "custom_http_v1"
    assert replace(response, adapter_ref="local_mock_v1").adapter_ref == "local_mock_v1"
    with pytest.raises(ValueError, match="_v<正整数>"):
        replace(response, adapter_ref="custom_http")


def test_model_provider_response_rejects_string_finish_reason() -> None:
    """响应结束原因不能用同文的普通字符串替代枚举。"""
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="受控回答"))
    response_values: dict[str, Any] = {
        "output_text": turn.message.content_text, "request_hash": _MODEL_REQUEST_HASH,
        "provider_input_hash": _MODEL_PROVIDER_INPUT_HASH, "finish_reason": "stop",
        "adapter_ref": "custom_http_v1", "native_turn": turn,
    }
    with pytest.raises(ValueError, match="finish_reason"):
        ModelProviderResponse(**response_values)


def test_uuidv7_acceptance_matches_standard_parser_for_all_version_and_variant_bits() -> None:
    """完整遍历版本与变体半字节，规范文本的准入必须与标准 UUID 位解析一致。"""
    seed = "019abcde-f012-7456-89ab-cdef01234567"
    for version in "0123456789abcdef":
        for variant in "0123456789abcdef":
            value = seed[:14] + version + seed[15:19] + variant + seed[20:]
            parsed = uuid.UUID(value)
            if parsed.version == 7 and parsed.variant == uuid.RFC_4122:
                assert require_uuidv7_v1(value, field_name="reference") is value
            else:
                with pytest.raises(KnowledgeContractError, match="^reference 必须为规范小写 UUIDv7$"):
                    require_uuidv7_v1(value, field_name="reference")


@pytest.mark.parametrize(
    ("value", "diagnostic"),
    (
        (None, "必须为 UUIDv7 文本"),
        (7, "必须为 UUIDv7 文本"),
        (b"019abcde-f012-7456-89ab-cdef01234567", "必须为 UUIDv7 文本"),
        ("", "必须为 UUIDv7 文本"),
        ("019abcde-f012-7456-89ab-cdef01234567\n", "必须为 UUIDv7 文本"),
        ("019abcde-f012-7456-89ab-cdef01234567 ", "必须为 UUIDv7 文本"),
        ("\ud80019abcde-f012-7456-89ab-cdef01234567", "必须为 UUIDv7 文本"),
        ("019ABCDE-F012-7456-89AB-CDEF01234567", "必须为规范小写 UUIDv7"),
        ("019abcdef012745689abcdef01234567", "必须为规范小写 UUIDv7"),
        ("{019abcde-f012-7456-89ab-cdef01234567}", "必须为规范小写 UUIDv7"),
        ("urn:uuid:019abcde-f012-7456-89ab-cdef01234567", "必须为规范小写 UUIDv7"),
        ("０19abcde-f012-7456-89ab-cdef01234567", "必须为规范小写 UUIDv7"),
    ),
)
def test_uuidv7_keeps_parse_failures_and_noncanonical_field_diagnostics(value: object, diagnostic: str) -> None:
    """非文本、解析失败和可解析的非规范输入仍按当前字段给出原错误分类。"""
    for field_name in ("first_reference", "changed_reference"):
        with pytest.raises(KnowledgeContractError, match=f"^{field_name} {diagnostic}$"):
            require_uuidv7_v1(value, field_name=field_name)


def test_uuidv7_string_subclass_retains_its_parser_method_semantics() -> None:
    """外观规范的字符串子类仍经过原解析器，不能绕过其实际 replace 行为。"""

    class ParserSensitiveText(str):
        """通过 replace 拒绝解析的字符串子类。"""

        def replace(self, old: str, new: str, count: SupportsIndex = -1, /) -> str:
            """用确定性失败标记原 UUID 解析路径确实读取了子类方法。"""
            raise ValueError("subclass_parser_rejected")

    value = ParserSensitiveText("019abcde-f012-7456-89ab-cdef01234567")
    with pytest.raises(KnowledgeContractError, match="^reference 必须为 UUIDv7 文本$"):
        require_uuidv7_v1(value, field_name="reference")
