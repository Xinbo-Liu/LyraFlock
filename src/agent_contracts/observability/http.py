"""定义后端、网关与运维工具共享的 HTTP 日志协议闭集。

这里保存机器日志 Schema、生命周期枚举、边缘路由分类、安全字段投影及字段关系。HTTP 操作由
``agent_contracts.integration.operations`` 登记；Caddyfile 中无法直接导入 Python 的声明由 adapted-config
检查与本模块逐项核对。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal, TypeGuard, get_args
from uuid import UUID

from agent_contracts.foundation.references import is_structured_log_reference
from agent_contracts.foundation.upstream import SafeUpstreamErrorReason

DEPLOYMENT_LOG_EVENT_SCHEMA: Final[str] = "lyraflockDeploymentLogEvent/v3"
HTTP_SERVER_REQUEST_STARTED_EVENT: Final[str] = "http.server.request.started"
HTTP_SERVER_REQUEST_COMPLETED_EVENT: Final[str] = "http.server.request.completed"
HTTP_EDGE_REQUEST_COMPLETED_EVENT: Final[str] = "http.edge.request.completed"
HTTP_EDGE_COMPLETED_STATUS: Final[str] = "completed"
HTTP_OTHER_METHOD: Final[Literal["OTHER"]] = "OTHER"
MAX_STRUCTURED_LOG_INTEGER: Final[int] = (1 << 63) - 1

type HttpObservedMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER"]
type StructuredObservationFieldKind = Literal["string", "integer"]


class HttpDirection(StrEnum):
    """以 AI 服务为中心的 HTTP 调用方向。"""

    SERVER = "server"
    EDGE = "edge"


class HttpEventStatus(StrEnum):
    """后端 HTTP 生命周期事件的闭合集合。"""

    STARTED = "started"
    SUCCESS = "success"
    REJECTED = "rejected"
    FAILED = "failed"
    DISCONNECTED = "disconnected"


class OperationKind(StrEnum):
    """非 HTTP 操作的稳定职责闭集。"""

    MESSAGE_EXECUTION = "message.execution"
    MODEL_GENERATION = "model.generation"
    TOOL_RESOLUTION = "tool.resolution"
    DOCUMENT_RESOLUTION = "document.resolution"
    DOCUMENT_READ = "document.read"
    DOCUMENT_AVAILABILITY = "document.availability"
    DOCUMENT_GENERATION = "document.generation"


class OperationStatus(StrEnum):
    """非 HTTP 操作开始态与唯一终态的状态闭集。"""

    STARTED = "started"
    SUCCESS = "success"
    REJECTED = "rejected"
    DEGRADED = "degraded"
    FAILED = "failed"


class HttpFailureStage(StrEnum):
    """生命周期终态最终归因位置的闭合集合。"""

    TRACE_CONTRACT = "trace_contract"
    SOURCE_POLICY = "source_policy"
    PROTOCOL_CONTRACT = "protocol_contract"
    AUTHENTICATION = "authentication"
    RATE_LIMIT = "rate_limit"
    REQUEST_FRAMING = "request_framing"
    REQUEST_VALIDATION = "request_validation"
    ROUTING = "routing"
    AUTHORIZATION_DECISION = "authorization"
    APPLICATION = "application"
    AUDIT_PERSISTENCE = "audit_persistence"
    RESPONSE_STREAM = "response_stream"
    UPSTREAM_BOUNDARY = "upstream_boundary"
    UPSTREAM_PROTOCOL = "upstream_protocol"
    UPSTREAM_APPLICATION = "upstream_application"
    UNHANDLED_EXCEPTION = "unhandled_exception"


class HttpSurfaceClass(StrEnum):
    """独立工作台及目录外的 HTTP 入口分类，不记录原路径。"""

    WORKBENCH = "workbench"


class HttpResponseMedia(StrEnum):
    """HTTP 日志中的固定媒体标签。登记文件使用相应的 MIME 类型。"""

    JSON = "json"
    EVENT_STREAM = "event_stream"
    EMPTY = "empty"
    OTHER = "other"


class HttpEdgeRouteClass(StrEnum):
    """Caddy 每个互斥终点必须写入的固定路由类别。"""

    WORKBENCH = "workbench"
    EVENTS = "events"
    ALLOWED_UNKNOWN = "allowed_unknown"
    SOURCE_DENIED = "source_denied"


HTTP_BACKEND_DIRECTION_VALUES: Final[frozenset[str]] = frozenset(
    {HttpDirection.SERVER.value}
)
HTTP_EVENT_STATUS_VALUES: Final[frozenset[str]] = frozenset(status.value for status in HttpEventStatus)
OPERATION_KIND_VALUES: Final[frozenset[str]] = frozenset(kind.value for kind in OperationKind)
OPERATION_STATUS_VALUES: Final[frozenset[str]] = frozenset(status.value for status in OperationStatus)
MODEL_ROLE_VALUES: Final[frozenset[str]] = frozenset({"conversation_chat"})
UPSTREAM_REASON_VALUES: Final[frozenset[str]] = frozenset(reason.value for reason in SafeUpstreamErrorReason)
OPERATION_OUTCOME_REASON_VALUES: Final[frozenset[str]] = frozenset(
    {
        "blocked",
        "committed",
        "completed",
        "cursor_rejected",
        "degraded",
        "disconnected",
        "domain_rejected",
        "empty",
        "exhausted",
        "failed",
        "idempotency_conflict",
        "idempotency_in_progress",
        "idempotency_replayed",
        "idempotency_takeover",
        "invalid_output",
        "lease_lost",
        "local_fallback",
        "local_simulation",
        "low_confidence",
        "material_blocked",
        "model_selected",
        "needs_input",
        "no_match",
        "organization_selection_required",
        "provider_unavailable",
        "query_failed",
        "rate_limited",
        "rejected",
        "request_timeout",
        "retryable_failure",
        "rule_selected",
        "token_ready",
        "unsupported",
        "upstream_unavailable",
        "matched",
        "ambiguous",
        "not_found",
        "not_published",
        "permission_denied",
        "selection_conflict",
        "target_required",
        "too_broad",
        "version_changed",
        "file_identity_ambiguous",
        "complete_text",
        "synchronous_budget_exceeded",
        "synchronous_overview",
        "background_overview",
        "full_analysis",
    }
)
ACTIVE_SOURCE_FAILURE_REASON_VALUES: Final[frozenset[str]] = frozenset(
    {
        "access_state_unavailable",
        "active_version_missing",
        "knowledge_version_changed",
        "snapshot_unavailable",
        "deadline_exhausted",
        "integrity_failed",
        "space_unconfigured",
        "space_mapping_not_unique",
        "use_context_policy_blocked",
        "resource_saturated",
    }
)
STRUCTURED_FAILURE_REASON_VALUES: Final[frozenset[str]] = frozenset(
    {
        "HTTP_RUNTIME_LATE_START_CLEANUP_FAILED",
        "RUNTIME_LATE_START_CLEANUP_FAILED",
        "application_failed",
        *ACTIVE_SOURCE_FAILURE_REASON_VALUES,
        "audit_persistence_failed",
        "call_isolated",
        "call_setup_failed",
        "cancelled",
        "client_disconnected",
        "commit_failed",
        "context_expired",
        "context_too_far_future",
        "error_envelope_on_success_only_status",
        "failure_state_with_success_response",
        "domain_rejected",
        "idempotency_conflict",
        "idempotency_in_progress",
        "invalid_operation_error_contract",
        "invalid_response",
        "invalid_response_sequence",
        "invalid_response_status",
        "lease_lost",
        "lease_release_failed",
        "material_blocked",
        "missing_error_envelope",
        "missing_required_response_header",
        "network_boundary_rejected",
        "output_rejected",
        "provider_exception",
        "rate_limited",
        "response_contract_invalid",
        "response_incomplete",
        "result_render_failed",
        "organization_expiry_mismatch",
        "permission_expiry_mismatch",
        "read_budget_exhausted",
        "terminal_outcome_missing",
        "token_unavailable",
        "transaction_deadline_exceeded",
        "unexpected_exception",
        "unexpected_operation_status",
        "unexpected_response_media",
        "unregistered_operation_response",
        "unregistered_operation_validation_error",
        "unsupported_invocation",
        "upstream_snapshot_conflict",
        "upstream_failed",
        "worker_cancelled",
        *UPSTREAM_REASON_VALUES,
    }
)
STRUCTURED_LOG_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    {*HTTP_EVENT_STATUS_VALUES, *OPERATION_STATUS_VALUES, HTTP_EDGE_COMPLETED_STATUS}
)
HTTP_FAILURE_STAGE_VALUES: Final[frozenset[str]] = frozenset(stage.value for stage in HttpFailureStage)
_HTTP_RESPONSE_MEDIA: Final[Mapping[str, str]] = MappingProxyType({
    "application/json": HttpResponseMedia.JSON.value,
    "text/event-stream": HttpResponseMedia.EVENT_STREAM.value,
})
HTTP_RESPONSE_MEDIA_VALUES: Final[frozenset[str]] = frozenset(HttpResponseMedia).union(_HTTP_RESPONSE_MEDIA.values())
HTTP_SURFACE_CLASS_VALUES: Final[frozenset[str]] = frozenset(surface.value for surface in HttpSurfaceClass)
HTTP_EDGE_ROUTE_CLASS_VALUES: Final[frozenset[str]] = frozenset(route_class.value for route_class in HttpEdgeRouteClass)
HTTP_OBSERVED_METHOD_VALUES: Final[frozenset[str]] = frozenset(get_args(HttpObservedMethod.__value__))
HTTP_LOG_LEVEL_VALUES: Final[frozenset[str]] = frozenset({"debug", "info", "warning", "error", "critical"})
_HTTP_TERMINAL_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    {
        HttpEventStatus.SUCCESS.value,
        HttpEventStatus.REJECTED.value,
        HttpEventStatus.FAILED.value,
        HttpEventStatus.DISCONNECTED.value,
    }
)
_OPERATION_TERMINAL_STATUS_VALUES: Final[frozenset[str]] = OPERATION_STATUS_VALUES - frozenset(
    {OperationStatus.STARTED.value}
)
OPERATION_EVENT_RELATIONS: Final[MappingProxyType[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {f"{kind.value}.started": (kind.value, frozenset({OperationStatus.STARTED.value})) for kind in OperationKind}
    | {f"{kind.value}.completed": (kind.value, _OPERATION_TERMINAL_STATUS_VALUES) for kind in OperationKind}
)
_HTTP_SERVER_FAILURE_STAGE_VALUES: Final[frozenset[str]] = HTTP_FAILURE_STAGE_VALUES - frozenset(
    {
        HttpFailureStage.UPSTREAM_BOUNDARY.value,
        HttpFailureStage.UPSTREAM_PROTOCOL.value,
        HttpFailureStage.UPSTREAM_APPLICATION.value,
    }
)
_HTTP_SERVER_REJECTION_STAGES: Final[frozenset[HttpFailureStage]] = frozenset(
    {
        HttpFailureStage.TRACE_CONTRACT,
        HttpFailureStage.SOURCE_POLICY,
        HttpFailureStage.PROTOCOL_CONTRACT,
        HttpFailureStage.AUTHENTICATION,
        HttpFailureStage.RATE_LIMIT,
        HttpFailureStage.REQUEST_FRAMING,
        HttpFailureStage.REQUEST_VALIDATION,
        HttpFailureStage.ROUTING,
        HttpFailureStage.AUTHORIZATION_DECISION,
        HttpFailureStage.APPLICATION,
    }
)
_HTTP_SERVER_REJECTION_STAGE_VALUES: Final[frozenset[str]] = frozenset(
    stage.value for stage in _HTTP_SERVER_REJECTION_STAGES
)
HTTP_BACKEND_EVENT_RELATIONS: Final[MappingProxyType[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {
        HTTP_SERVER_REQUEST_STARTED_EVENT: (
            HttpDirection.SERVER.value,
            frozenset({HttpEventStatus.STARTED.value}),
        ),
        HTTP_SERVER_REQUEST_COMPLETED_EVENT: (
            HttpDirection.SERVER.value,
            _HTTP_TERMINAL_STATUS_VALUES,
        ),
    }
)
_HTTP_SERVER_TERMINAL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "request_body_complete",
        "request_bytes",
        "response_body_complete",
        "response_bytes",
        "response_media",
    }
)
_HTTP_FAILURE_FIELDS: Final[frozenset[str]] = frozenset({"error_code", "failure_reason", "failure_stage"})
_HTTP_TERMINAL_ONLY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "duration_ms",
        "http_status",
        *_HTTP_FAILURE_FIELDS,
        *_HTTP_SERVER_TERMINAL_FIELDS,
    }
)
_OPERATION_TERMINAL_ONLY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "duration_ms",
        "upstream_http_status",
        "attempt_count",
        "event_count",
        "result_ref",
        "event_ref",
        "outcome_reason",
        "upstream_reason",
        *_HTTP_FAILURE_FIELDS,
    }
)
HTTP_EXCLUSIVE_SEMANTIC_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "direction",
        "http_method",
        "http_status",
        "operation_id",
        *_HTTP_SERVER_TERMINAL_FIELDS,
        "route_class",
        "surface_class",
    }
)
HTTP_LIFECYCLE_SEMANTIC_FIELDS: Final[frozenset[str]] = frozenset(
    {
        *HTTP_EXCLUSIVE_SEMANTIC_FIELDS,
        *_HTTP_FAILURE_FIELDS,
        "duration_ms",
        "event_name",
        "parent_span_id",
        "status",
    }
)
HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS: Final[MappingProxyType[str, int]] = MappingProxyType(
    {
        HttpEdgeRouteClass.ALLOWED_UNKNOWN.value: 404,
        HttpEdgeRouteClass.SOURCE_DENIED.value: 403,
    }
)
_GATEWAY_EDGE_REQUIRED_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "level",
        "logger",
        "event_name",
        "direction",
        "http_method",
        "route_class",
        "status",
        "http_status",
        "duration_ms",
        "request_bytes",
        "response_bytes",
    }
)
GATEWAY_EDGE_FIELDS = _GATEWAY_EDGE_REQUIRED_FIELDS | {"trace_id"}


def is_valid_gateway_edge_http_event(fields: Mapping[str, object]) -> bool:
    """校验 Caddy 输出经统一适配后的边缘 HTTP 终态关系。

    参数:
        fields（Mapping[str, object]）表示已把 Caddy 原始字段名、秒级耗时和响应 Trace
            转换为机器日志字段的候选事件；不得包含自由 ``message``。

    返回:
        bool: 字段精确闭合，方法、路由类、状态、级别、计数和可选 Trace 关系一致时
        返回 ``True``；否则返回 ``False``。

    边界:
        本函数只验证规范化事件；Caddy 原始 ``status/duration/bytes_read/size`` 如何转换仍由
        Caddy 日志投影负责。网关自行响应时使用登记状态码，可携带网关生成的规范 UUID。
    """

    field_names = frozenset(fields)
    if not _GATEWAY_EDGE_REQUIRED_FIELDS <= field_names <= GATEWAY_EDGE_FIELDS:
        return False
    http_method = fields.get("http_method")
    route_class = fields.get("route_class")
    http_status = fields.get("http_status")
    if (
        fields.get("event_name") != HTTP_EDGE_REQUEST_COMPLETED_EVENT
        or fields.get("direction") != HttpDirection.EDGE.value
        or fields.get("status") != HTTP_EDGE_COMPLETED_STATUS
        or fields.get("logger") != "caddy.access"
        or not isinstance(http_method, str)
        or http_method not in HTTP_OBSERVED_METHOD_VALUES
        or not isinstance(route_class, str)
        or route_class not in HTTP_EDGE_ROUTE_CLASS_VALUES
        or type(http_status) is not int
        or not 100 <= http_status <= 599
        or fields.get("level") != expected_edge_http_level_v1(http_status)
    ):
        return False
    for field_name in ("duration_ms", "request_bytes", "response_bytes"):
        value = fields.get(field_name)
        if type(value) is not int or not 0 <= value <= MAX_STRUCTURED_LOG_INTEGER:
            return False
    if "trace_id" in fields and not is_structured_log_reference(
        "trace_id",
        fields["trace_id"],
    ):
        return False
    direct_status = HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS.get(route_class)
    if direct_status is None:
        return True
    if http_status != direct_status:
        return False
    if "trace_id" not in fields:
        return True
    trace = fields["trace_id"]
    try:
        return isinstance(trace, str) and str(UUID(trace)) == trace
    except ValueError:
        return False


# 非 HTTP 运行事件只允许不可逆安全引用、稳定分类与计数，不接收请求/响应正文派生文本。这个有序
# 规格同时提供 emitter 白名单、机器投影类型和人工单行显示顺序；引用字段还必须通过字段专属前缀
# 与长度校验，禁止把业务原文、真实地址、任意幂等键或内容 hash 冒充关联标识。
STRUCTURED_OBSERVATION_FIELD_SPECS: Final[tuple[tuple[str, StructuredObservationFieldKind], ...]] = (
    ("operation_kind", "string"),
    ("conversation_ref", "string"),
    ("message_ref", "string"),
    ("execution_ref", "string"),
    ("idempotency_ref", "string"),
    ("invocation_ref", "string"),
    ("agent_task_ref", "string"),
    ("step_ref", "string"),
    ("round_number", "integer"),
    ("result_ref", "string"),
    ("event_ref", "string"),
    ("audit_ref", "string"),
    ("snapshot_ref", "string"),
    ("model_role", "string"),
    ("material_state", "string"),
    ("knowledge_state", "string"),
    ("model_action", "string"),
    ("outcome_reason", "string"),
    ("upstream_reason", "string"),
    ("upstream_http_status", "integer"),
    ("attempt_count", "integer"),
    ("event_count", "integer"),
    ("dropped_field_count", "integer"),
)
STRUCTURED_OBSERVATION_STRING_FIELDS: Final[frozenset[str]] = frozenset(
    field_name for field_name, field_kind in STRUCTURED_OBSERVATION_FIELD_SPECS if field_kind == "string"
)
STRUCTURED_OBSERVATION_INTEGER_FIELDS: Final[frozenset[str]] = frozenset(
    field_name for field_name, field_kind in STRUCTURED_OBSERVATION_FIELD_SPECS if field_kind == "integer"
)

STRUCTURED_LOG_STRING_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "application_version",
        "direction",
        "error_code",
        "event_name",
        "failure_reason",
        "failure_stage",
        "http_method",
        "level",
        "logger",
        "message",
        "operation_id",
        "parent_span_id",
        "response_media",
        "route_class",
        "span_id",
        "status",
        "surface_class",
        "timestamp",
        "trace_id",
        *STRUCTURED_OBSERVATION_STRING_FIELDS,
    }
)
STRUCTURED_LOG_INTEGER_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "duration_ms",
        "http_status",
        "request_bytes",
        "response_bytes",
        *STRUCTURED_OBSERVATION_INTEGER_FIELDS,
    }
)
STRUCTURED_LOG_BOOLEAN_FIELDS: Final[frozenset[str]] = frozenset({"request_body_complete", "response_body_complete"})
STRUCTURED_LOG_REFERENCE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "trace_id",
        "span_id",
        "parent_span_id",
        "operation_id",
        "conversation_ref",
        "message_ref",
        "execution_ref",
        "idempotency_ref",
        "invocation_ref",
        "agent_task_ref",
        "step_ref",
        "result_ref",
        "event_ref",
        "audit_ref",
        "snapshot_ref",
    }
)
STRUCTURED_LOG_CLOSED_STRING_VALUES: Final[MappingProxyType[str, frozenset[str]]] = MappingProxyType(
    {
        "direction": HTTP_BACKEND_DIRECTION_VALUES,
        "failure_stage": HTTP_FAILURE_STAGE_VALUES,
        "http_method": HTTP_OBSERVED_METHOD_VALUES,
        "operation_kind": OPERATION_KIND_VALUES,
        "model_role": MODEL_ROLE_VALUES,
        "material_state": frozenset(
            {"not_requested", "no_material_context", "citation_only", "material_snippets_available"}
        ),
        "knowledge_state": frozenset({"selected", "not_selected", "disabled", "unavailable"}),
        "model_action": frozenset({"answer", "query", "tool", "clarify", "document"}),
        "outcome_reason": OPERATION_OUTCOME_REASON_VALUES,
        "upstream_reason": UPSTREAM_REASON_VALUES,
        "failure_reason": STRUCTURED_FAILURE_REASON_VALUES,
        "response_media": HTTP_RESPONSE_MEDIA_VALUES,
        "route_class": HTTP_EDGE_ROUTE_CLASS_VALUES,
        "status": STRUCTURED_LOG_STATUS_VALUES,
        "surface_class": HTTP_SURFACE_CLASS_VALUES,
    }
)


def operation_event_name(operation_kind: OperationKind, status: OperationStatus) -> str:
    """从非 HTTP 操作种类和状态派生唯一事件名。

    参数:
        operation_kind（OperationKind）表示当前操作类别。
        status（OperationStatus）表示开始态或唯一终态。

    返回:
        str: 开始态返回 ``<kind>.started``，其余终态统一返回 ``<kind>.completed``。
    """

    suffix = "started" if status is OperationStatus.STARTED else "completed"
    return f"{operation_kind.value}.{suffix}"


def is_valid_operation_lifecycle_event(fields: Mapping[str, object]) -> bool:
    """校验非 HTTP 操作事件的身份、字段类型及开始/终态关系。

    参数:
        fields（Mapping[str, object]）表示 emitter 或 formatter 阶段的结构化字段。

    返回:
        bool: 事件名、职责、状态、关联引用、失败归因及日志级别构成单一事实时返回 ``True``；
        HTTP 专属字段、非法引用或矛盾终态返回 ``False``。嵌套异常证据由诊断封套校验。
    """

    event_name = fields.get("event_name")
    relation = OPERATION_EVENT_RELATIONS.get(event_name) if isinstance(event_name, str) else None
    operation_kind = fields.get("operation_kind")
    status = fields.get("status")
    if (
        relation is None
        or operation_kind != relation[0]
        or not isinstance(status, str)
        or status not in relation[1]
        or any(key in fields for key in HTTP_EXCLUSIVE_SEMANTIC_FIELDS)
        or not all(isinstance(fields.get(key), str) for key in ("trace_id", "span_id"))
    ):
        return False
    for reference_field in STRUCTURED_LOG_REFERENCE_FIELDS:
        if reference_field in fields and not is_structured_log_reference(
            reference_field,
            fields[reference_field],
        ):
            return False
    if fields.get("parent_span_id") == fields.get("span_id"):
        return False
    for field_name in STRUCTURED_OBSERVATION_STRING_FIELDS:
        if field_name in fields and not isinstance(fields[field_name], str):
            return False
    for field_name, allowed_values in STRUCTURED_LOG_CLOSED_STRING_VALUES.items():
        if field_name in fields and fields[field_name] not in allowed_values:
            return False
    for field_name in STRUCTURED_OBSERVATION_INTEGER_FIELDS | frozenset({"duration_ms", "upstream_http_status"}):
        value = fields.get(field_name)
        if field_name in fields and (type(value) is not int or not 0 <= value <= MAX_STRUCTURED_LOG_INTEGER):
            return False
    upstream_http_status = fields.get("upstream_http_status")
    if upstream_http_status is not None and not (
        type(upstream_http_status) is int and 100 <= upstream_http_status <= 599
    ):
        return False
    if (
        operation_kind
        in {
            OperationKind.MODEL_GENERATION.value,
        }
        and status != OperationStatus.STARTED.value
        and "attempt_count" in fields
        and fields["attempt_count"] not in {0, 1}
    ):
        # 一次模型生成事件只覆盖一次实现调用，尝试次数存在时只能为零或一。
        return False

    level = fields.get("level")
    if level is not None and level != expected_http_event_level_v1(fields):
        return False
    if status == OperationStatus.STARTED.value:
        return not any(key in fields for key in _OPERATION_TERMINAL_ONLY_FIELDS)
    if status == OperationStatus.SUCCESS.value:
        return not any(key in fields for key in _HTTP_FAILURE_FIELDS)
    if status == OperationStatus.REJECTED.value:
        return (
            isinstance(fields.get("failure_stage"), str)
            and fields.get("failure_stage") in HTTP_FAILURE_STAGE_VALUES
            and (isinstance(fields.get("failure_reason"), str) or isinstance(fields.get("error_code"), str))
        )
    if status == OperationStatus.DEGRADED.value:
        failure_stage = fields.get("failure_stage")
        return "error_code" not in fields and (failure_stage is None or failure_stage in HTTP_FAILURE_STAGE_VALUES)
    return (
        status == OperationStatus.FAILED.value
        and fields.get("failure_stage") in HTTP_FAILURE_STAGE_VALUES
        and isinstance(fields.get("failure_reason"), str)
    )


def _observed_method(value: str) -> TypeGuard[HttpObservedMethod]:
    """只认可固定 HTTP 方法集合中的字面值。"""
    return value in HTTP_OBSERVED_METHOD_VALUES


def normalize_observed_http_method(method: str) -> HttpObservedMethod:
    """把任意 HTTP 方法归一化为登记的方法或固定 ``OTHER``。

    参数:
        method（str）表示待归一化的方法文本；匹配时不区分大小写。

    返回:
        HttpObservedMethod: 已登记的方法枚举；未登记文本统一返回 ``OTHER``。
    """

    value = method.upper()
    return value if _observed_method(value) else HTTP_OTHER_METHOD


def is_server_rejection_stage(stage: HttpFailureStage) -> bool:
    """判断入站失败阶段是否允许表达为已处理 HTTP 拒绝。

    参数:
        stage（HttpFailureStage）表示生命周期终态的闭集归因阶段。

    返回:
        bool: 请求/协议/认证授权或应用层的已处理拒绝返回 ``True``；审计持久化、响应流和未处理
        异常等必须保持 ``failed`` 的阶段返回 ``False``。
    """

    return stage in _HTTP_SERVER_REJECTION_STAGES


def expected_http_response_media(media_type: object) -> str | None:
    """从操作目录取安全媒体值。JSON 和事件流沿用历史标签，文件保留登记的 MIME 类型。"""
    return _HTTP_RESPONSE_MEDIA.get(media_type) if isinstance(media_type, str) else None


def http_access_event_name(direction: HttpDirection, status: HttpEventStatus) -> str:
    """从后端方向与生命周期状态派生唯一合法事件名。

    参数:
        direction（HttpDirection）表示服务端入站或客户端出站方向。
        status（HttpEventStatus）表示开始态或某个终态；所有终态共享 completed 事件名。

    返回:
        str: 与方向和生命周期状态唯一对应的固定事件名。

    异常:
        ValueError: ``direction`` 为只属于网关事件的 ``edge`` 时抛出。
    """

    if direction is HttpDirection.EDGE:
        raise ValueError("后端生命周期事件不得使用 edge 方向")
    return (
        HTTP_SERVER_REQUEST_STARTED_EVENT if status is HttpEventStatus.STARTED else HTTP_SERVER_REQUEST_COMPLETED_EVENT
    )


def _backend_event_identity(fields: Mapping[str, object]) -> tuple[str, str] | None:
    """解析已投影事件的方向与状态，并拒绝未知事件名或基础身份缺失。

    参数:
        fields（Mapping[str, object]）表示已经通过基础字段类型投影、尚未验证字段关系的事件。

    返回:
        tuple[str, str] | None: 事件名、方向、状态和基础关联字段一致时返回方向与状态；否则返回
        ``None``，调用方不得把该记录解释为后端 HTTP 生命周期。
    """

    event_name = fields.get("event_name")
    relation = HTTP_BACKEND_EVENT_RELATIONS.get(event_name) if isinstance(event_name, str) else None
    direction = fields.get("direction")
    status = fields.get("status")
    if (
        relation is None
        or direction != relation[0]
        or not isinstance(direction, str)
        or not isinstance(status, str)
        or status not in relation[1]
        or not all(
            isinstance(fields.get(key), str) for key in ("application_version", "trace_id", "span_id", "http_method")
        )
        or fields.get("http_method") not in HTTP_OBSERVED_METHOD_VALUES
        or fields.get("surface_class") != HttpSurfaceClass.WORKBENCH
        or "operation_id" in fields or "operation_group" in fields
        or "route_class" in fields
    ):
        return None
    return direction, status


def _valid_backend_terminal_relation(
    fields: Mapping[str, object], *, status: str,
) -> bool:
    """检查请求完成程度、状态、异常与流式断连是否一致。

    参数:
        fields（Mapping[str, object]）为完成基础字段校验的结构化记录。
        status（str）表示生命周期状态。

    返回:
        bool: 请求的开始或终止记录是否完整且无矛盾。
    """
    if status == HttpEventStatus.STARTED.value:
        return not any(key in fields for key in _HTTP_TERMINAL_ONLY_FIELDS)
    if not all(
        key in fields for key in ("request_bytes", "request_body_complete", "response_bytes", "response_body_complete")
    ):
        return False
    if any(
        type(value) is not int or not 0 <= value <= MAX_STRUCTURED_LOG_INTEGER
        for value in (fields["request_bytes"], fields["response_bytes"])
    ) or any(type(fields[key]) is not bool for key in ("request_body_complete", "response_body_complete")):
        return False
    if "response_media" in fields:
        media = fields["response_media"]
        if not isinstance(media, str) or media not in HTTP_RESPONSE_MEDIA_VALUES:
            return False
    http_status = fields.get("http_status")
    if status == HttpEventStatus.SUCCESS.value:
        return (
            type(http_status) is int
            and 200 <= http_status < 400
            and fields.get("response_body_complete") is True
            and not any(key in fields for key in _HTTP_FAILURE_FIELDS)
        )
    failure_stage = fields.get("failure_stage")
    if not isinstance(failure_stage, str) or failure_stage not in _HTTP_SERVER_FAILURE_STAGE_VALUES:
        return False
    if status == HttpEventStatus.REJECTED.value:
        return (
            type(http_status) is int
            and 400 <= http_status < 500
            and failure_stage in _HTTP_SERVER_REJECTION_STAGE_VALUES
            and fields.get("response_body_complete") is True
        )
    if status == HttpEventStatus.DISCONNECTED.value:
        return (
            failure_stage == HttpFailureStage.RESPONSE_STREAM.value
            and fields.get("failure_reason") == "client_disconnected"
        )
    if status != HttpEventStatus.FAILED.value:
        return False
    if (
        isinstance(fields.get("error_code"), str)
        and type(http_status) is int
        and fields.get("response_media") != HttpResponseMedia.JSON.value
    ):
        return (
            failure_stage == HttpFailureStage.PROTOCOL_CONTRACT.value
            and fields.get("failure_reason") == "unexpected_response_media"
        )
    return True


def expected_edge_http_level_v1(http_status: int) -> str:
    """边缘 HTTP 的 4xx 为 warning、5xx 为 error，其余为 info。"""
    return "error" if http_status >= 500 else "warning" if http_status >= 400 else "info"


def expected_http_event_level_v1(fields: Mapping[str, object]) -> str | None:
    """生产、关系核验和历史投影共同使用 HTTP 与操作终态级别。"""
    return http_result_level_v1(fields.get("event_name"), fields.get("status"), fields)


def http_result_level_v1(event: object, status: object, context: Mapping[str, object]) -> str | None:
    """从事件名、结果及上下文取最低级别；诊断外层与结构化 HTTP 记录共用。"""
    if isinstance(event, str) and event in HTTP_BACKEND_EVENT_RELATIONS:
        if status in {HttpEventStatus.STARTED.value, HttpEventStatus.SUCCESS.value}:
            return "info"
        if status == HttpEventStatus.DISCONNECTED.value:
            return "warning"
        if status == HttpEventStatus.REJECTED.value:
            http_status = context.get("http_status")
            return "error" if type(http_status) is int and http_status >= 500 else "warning"
        if status == HttpEventStatus.FAILED.value:
            return "error"
    elif context.get("operation_kind") in OPERATION_KIND_VALUES:
        if status in {OperationStatus.STARTED.value, OperationStatus.SUCCESS.value}:
            return "info"
        if status in {OperationStatus.REJECTED.value, OperationStatus.DEGRADED.value}:
            return "warning"
        if status == OperationStatus.FAILED.value:
            return "error"
    return None


def is_valid_backend_http_event(fields: Mapping[str, object]) -> bool:
    """校验后端 HTTP 事件的身份、方向、状态和阶段字段是否构成完整事实。

    参数:
        fields（Mapping[str, object]）表示已完成基础类型与闭集投影的单条结构化日志字段。

    返回:
        bool: 已知 HTTP 事件名与方向、状态、操作身份及开始/终态专属字段全部一致时返回
        ``True``；通用事件、缺字段或自相矛盾事件返回 ``False``。
    """

    if any(
        reference_field in fields and not is_structured_log_reference(reference_field, fields[reference_field])
        for reference_field in STRUCTURED_LOG_REFERENCE_FIELDS
    ):
        return False
    identity = _backend_event_identity(fields)
    if identity is None:
        return False
    _, status = identity
    if not _valid_backend_terminal_relation(fields, status=status):
        return False
    level = fields.get("level")
    return level is None or level == expected_http_event_level_v1(fields)
