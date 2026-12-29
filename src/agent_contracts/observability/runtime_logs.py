"""工作台与宿主管理共用的运行诊断合同；投影登记元数据及固定 Uvicorn 生命周期行，不传递日志原文。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal, TypeGuard, get_args

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_MANAGED_SERVICE_PATTERN_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_PATTERN_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1,
    WORKBENCH_JOURNAL_RETENTION_V1,
    WORKBENCH_SERVICE_UNITS_V1,
    JournalRetentionPolicyV1,
    workbench_native_service_v1,
)
from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.diagnostics import (
    ANSWER_STREAM_END_REASONS,
    DiagnosticEventName,
    ModelGatewayPhase,
    diagnostic_event_level_v1,
    stronger_log_level_v1,
)
from agent_contracts.observability.failure_location import (
    is_failure_location_record_v1,
    is_task_failure_code_v1,
    is_task_failure_receipt_v1,
)
from agent_contracts.observability.http import (
    HTTP_BACKEND_EVENT_RELATIONS,
    HTTP_EDGE_REQUEST_COMPLETED_EVENT,
    HTTP_EVENT_STATUS_VALUES,
    HTTP_FAILURE_STAGE_VALUES,
    OPERATION_EVENT_RELATIONS,
    OPERATION_STATUS_VALUES,
    STRUCTURED_FAILURE_REASON_VALUES,
    STRUCTURED_LOG_CLOSED_STRING_VALUES,
    expected_http_event_level_v1,
)
from agent_contracts.observability.http_envelope import diagnostic_http_fields_v1
from agent_contracts.observability.knowledge_read import KNOWLEDGE_READ_METRICS
from agent_contracts.observability.ocr import OcrDiagnosticV1, read_ocr_diagnostic_v1
from agent_contracts.observability.phases import (
    RUNTIME_PHASE_REASONS_V1,
    RUNTIME_PHASES_V1,
    is_runtime_phase_record_v1,
)
from agent_contracts.observability.service_logs import (
    is_uvicorn_request_warning_v1,
    project_caddy_metadata_v1,
    require_third_party_metadata_v1,
    third_party_log_identity_v1,
)
from agent_contracts.observability.task_authorization import (
    is_task_authorization_failure_v1,
    is_task_authorization_measurement_v1,
)
from agent_contracts.runtime.tool_catalog import SCHEMA_WORKER_ERROR_CODES

type LogLevelV1 = Literal["debug", "info", "warning", "error", "critical", "unknown"]
type LogSourceV1 = Literal["workbench", "https", "postgres", "qdrant", "tei", "task"]
type LogReadStateV1 = Literal["available", "empty", "unavailable", "partial", "cursor_expired"]
type RuntimeCapacityTierV1 = Literal["normal", "imports_paused", "writes_blocked", "emergency"]

_LOG_LEVELS_V1: Final[frozenset[str]] = frozenset(get_args(LogLevelV1.__value__))
_LOG_SOURCES_V1: Final[frozenset[str]] = frozenset(get_args(LogSourceV1.__value__))
_PERSISTENT_LOG_SOURCE_ROLES_V1: Final[frozenset[str]] = frozenset(
    role for role, _unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1
)
if (
    not _PERSISTENT_LOG_SOURCE_ROLES_V1 <= _LOG_SOURCES_V1
    or _PERSISTENT_LOG_SOURCE_ROLES_V1 & {"workbench", "https", "task"}
):
    raise RuntimeError("知识持久服务角色与运行日志来源闭集不一致")

RUNTIME_DIAGNOSTICS_REQUEST_INVALID_EXIT_CODE_V1: Final[int] = 64
RUNTIME_DIAGNOSTICS_SOURCE_UNAVAILABLE_EXIT_CODE_V1: Final[int] = 65
RUNTIME_DIAGNOSTICS_RESPONSE_MAX_BYTES_V1: Final[int] = 4 * 1024 * 1024
RUNTIME_NORMAL_SUMMARY_EVENTS_V1: Final[frozenset[str]] = frozenset({
    "service_lifecycle", "qdrant_greeting", "docker_container_name",
})
UVICORN_LIFECYCLE_MESSAGES_V1: Final[frozenset[str]] = frozenset({
    "Waiting for application startup.",
    "Application startup complete.",
    "Shutting down",
    "Waiting for application shutdown.",
    "Application shutdown complete.",
    "Waiting for connections to close. (CTRL+C to force quit)",
    "Waiting for background tasks to complete. (CTRL+C to force quit)",
})

RUNTIME_LOG_UNITS_V1 = (
    *WORKBENCH_SERVICE_UNITS_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_PATTERN_V1,
    KNOWLEDGE_MANAGED_SERVICE_PATTERN_V1,
    WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1 + "*.service",
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_AGENT_TASK = re.compile(r"task_[A-Za-z0-9_-]{1,120}")
_STEP = re.compile(r"(?:step|call)_[A-Za-z0-9_-]{1,128}")
_INVOCATION = re.compile(r"(?:minv|tcall|rres)_[A-Za-z0-9_-]{1,128}")
_STATES = frozenset({"started", "completed", "failed", "unknown", "accepted", "running", "succeeded",
                     "result_unknown", "canceled", "orphaned", "denied", "cancelled", "ok", "error"}) \
    | HTTP_EVENT_STATUS_VALUES | OPERATION_STATUS_VALUES
REGISTERED_RUNTIME_EVENTS_V1 = frozenset(item.value for item in DiagnosticEventName).union(
    HTTP_BACKEND_EVENT_RELATIONS, OPERATION_EVENT_RELATIONS, (HTTP_EDGE_REQUEST_COMPLETED_EVENT,),
)
_QDRANT_PREFIX = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\s+"
    r"(INFO|WARN|ERROR|DEBUG|TRACE)\b"
)
_QDRANT_GREETING_LINES = frozenset(line.rstrip() for line in (
    r"           _                 _    ",
    r"  __ _  __| |_ __ __ _ _ __ | |_  ",
    r" / _` |/ _` | '__/ _` | '_ \| __| ",
    r"| (_| | (_| | | | (_| | | | | |_  ",
    r" \__, |\__,_|_|  \__,_|_| |_|\__| ",
    r"    |_|                           ",
)) | {
    "Access web UI at http://localhost:6333/dashboard",
    "Agentic Skills: https://skills.qdrant.tech/",
}
_QDRANT_GREETING_VERSION = re.compile(
    r"Version: [0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?:, build: [0-9a-f]{8})?"
)
_PERSISTENT_CONTAINER_NAMES_V1 = {
    role: unit.removesuffix(".service") for role, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1
}
_POSTGRES_PREFIX = re.compile(
    r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:\s+[A-Za-z0-9+:-]+)?\s+\[\d+\]\s+"
    r"(LOG|ERROR|FATAL|PANIC|WARNING|NOTICE|INFO|DEBUG):"
)
_EXTERNAL_LEVELS: Final[dict[str, LogLevelV1]] = {
    "TRACE": "debug", "DEBUG": "debug", "INFO": "info", "LOG": "info", "NOTICE": "info",
    "WARN": "warning", "WARNING": "warning", "ERROR": "error", "FATAL": "critical", "PANIC": "critical",
    "debug": "debug", "info": "info", "warn": "warning", "error": "error",
}
_TEI_KEYS = frozenset({
    frozenset({"filename", "level", "line_number", "message", "target", "timestamp"}),
    frozenset({"filename", "level", "line_number", "message", "span", "spans", "target", "timestamp"}),
})
_UVICORN_PROCESS = re.compile(r"(?:Started|Finished) server process \[\d+\]")
_UVICORN_LISTEN = re.compile(r"Uvicorn running on http://[^ ]+ \(Press CTRL\+C to quit\)")


@dataclass(frozen=True, slots=True)
class RuntimeLogQueryV1:
    """页面和 CLI 共用的查询；宿主再次核参数，调用方不能选择 journal 路径或任意单元。"""

    since: datetime | None = None
    until: datetime | None = None
    level: LogLevelV1 | None = None
    source: LogSourceV1 | None = None
    trace_id: str | None = None
    operation_ref: str | None = None
    task_ref: str | None = None
    cursor: str | None = None
    direction: Literal["older", "newer"] = "older"
    limit: int = 500
    agent_task_ref: str | None = None
    state: str | None = None

    def __post_init__(self) -> None:
        """拒绝越界数量、无时区时间及非引用筛选，不接收任何 journal CLI 参数。"""

        if type(self.limit) is not int or not 1 <= self.limit <= 1000 or self.direction not in {"older", "newer"}:
            raise ValueError("diagnostics_query_invalid")
        for value in (self.since, self.until):
            if value is not None and (not isinstance(value, datetime) or value.utcoffset() is None):
                raise ValueError("diagnostics_time_invalid")
        if (
            self.level is not None
            and not _is_log_level_v1(self.level)
        ) or (
            self.source is not None
            and not _is_log_source_v1(self.source)
        ):
            raise ValueError("diagnostics_filter_invalid")
        if self.trace_id is not None and not is_safe_trace_reference(self.trace_id):
            raise ValueError("diagnostics_reference_invalid")
        if self.state is not None and (not isinstance(self.state, str) or self.state not in _STATES):
            raise ValueError("diagnostics_filter_invalid")
        for reference, pattern in ((self.operation_ref, _UUID), (self.task_ref, _UUID),
                                   (self.agent_task_ref, _AGENT_TASK)):
            if reference is not None and (not isinstance(reference, str) or pattern.fullmatch(reference) is None):
                raise ValueError("diagnostics_reference_invalid")
        if self.cursor is not None and (
            not isinstance(self.cursor, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,2048}", self.cursor) is None
        ):
            raise ValueError("diagnostics_cursor_invalid")


@dataclass(frozen=True, slots=True)
class RuntimeFailurePositionV1:
    """共享异常位置协议的页面投影，禁止绝对路径、变量和异常正文。"""

    exception_type: str
    module: str
    function: str
    line: int
    errno: int | None = None
    sqlstate: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeWorkerFailureV1:
    """领域已核失败子项的中立投影；attempt_count 使用十进制字符串保留 uint64 精度。"""

    operation_ref: str
    outbox_ref: str
    task_type: str
    phase: str
    failure_code: str
    attempt_count: str
    matched: bool = False


@dataclass(frozen=True, slots=True)
class RuntimeLogEventV1:
    """一条日志的安全分类；业务状态须另读原数据库，进程退出不能作为业务成功。"""

    event_id: str
    timestamp: datetime
    source: LogSourceV1
    level: LogLevelV1
    event: str = "unregistered_log"
    parse_status: Literal["registered", "unregistered", "malformed"] = "unregistered"
    phase: str | None = None
    duration_ms: int | None = None
    operation_ref: str | None = None
    task_ref: str | None = None
    trace_id: str | None = None
    state: str | None = None
    reason: str | None = None
    material_state: str | None = None
    knowledge_state: str | None = None
    model_action: str | None = None
    locations: list[RuntimeFailurePositionV1] = field(default_factory=list)
    processed_count: int | None = None
    worker_failure_count: int | None = None
    unit: str | None = None
    invocation_id: str | None = None
    http_status: int | None = None
    upstream_http_status: int | None = None
    error_code: str | None = None
    error_type: str | None = None
    errno: int | None = None
    worker_failures: list[RuntimeWorkerFailureV1] = field(default_factory=list)
    exit_status: int | None = None
    authorization_metrics: dict[str, int | float] | None = None
    agent_task_ref: str | None = None
    round_number: int | None = None
    step_ref: str | None = None
    invocation_ref: str | None = None
    span_id: str | None = None
    parent_span_id: str | None = None
    end_reason: str | None = None
    recorded_level: LogLevelV1 | None = None
    ocr: OcrDiagnosticV1 | None = None


@dataclass(frozen=True, slots=True)
class RuntimeMaintenanceSummaryV1:
    """本次扫描页内固定维护命令的零处理记录，不跨游标猜测成功次数。"""

    source: Literal["task"]
    unit_code: str
    command: str
    count: int
    first_at: datetime
    last_at: datetime


@dataclass(frozen=True, slots=True)
class RuntimeServiceSummaryV1:
    """页内已核正常且无操作关联的事件计数，不代替单轮执行或业务结果。"""

    source: LogSourceV1
    unit: str
    event: str
    level: Literal["info", "debug"]
    count: int
    first_at: datetime
    last_at: datetime


@dataclass(frozen=True, slots=True)
class RuntimeLogPageV1:
    """有界收集结果；游标按实际扫描位置推进，筛选未命中也不重复扫描。"""

    events: list[RuntimeLogEventV1]
    state: LogReadStateV1
    since: datetime
    until: datetime
    next_cursor: str | None = None
    follow_cursor: str | None = None
    reason: str | None = None
    scanned_count: int = 0
    elapsed_ms: int = 0
    maintenance_summaries: list[RuntimeMaintenanceSummaryV1] = field(default_factory=list)
    service_summaries: list[RuntimeServiceSummaryV1] = field(default_factory=list)
    missing_sources: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RuntimeServiceObservationV1:
    """systemd 服务事实；空值表示未取得，不把默认退出状态解释为执行记录。"""

    unit: str
    observation: Literal["available", "missing", "unavailable"]
    load_state: str | None = None
    active_state: str | None = None
    sub_state: str | None = None
    service_type: str | None = None
    remain_after_exit: bool | None = None
    result: str | None = None
    exit_code: int | None = None
    exit_status: int | None = None
    invocation_id: str | None = None
    started_at: datetime | None = None
    exited_at: datetime | None = None
    main_pid: int | None = None
    control_pid: int | None = None
    job_pending: bool | None = None


@dataclass(frozen=True, slots=True)
class RuntimeTimerObservationV1:
    """调度与执行分开；单调时钟计划保持启动后时间，不冒充 UTC 时间。"""

    unit: str
    observation: Literal["available", "missing", "unavailable"]
    load_state: str | None = None
    enabled_state: str | None = None
    active_state: str | None = None
    sub_state: str | None = None
    last_trigger_at: datetime | None = None
    next_trigger_at: datetime | None = None
    next_trigger_monotonic: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimePersistentComponentV1:
    """常驻服务及保持激活的运行目录准备服务。"""

    unit: str
    service: RuntimeServiceObservationV1
    kind: Literal["persistent_service"]


@dataclass(frozen=True, slots=True)
class RuntimeScheduledComponentV1:
    """分别保留执行、调度和已核验的启用阻断；空阻断不代表调度已启用。"""

    unit: str
    service: RuntimeServiceObservationV1
    timer: RuntimeTimerObservationV1
    kind: Literal["scheduled_task"]
    activation_blocker: Literal[
        "evaluation_calibration_required", "evaluation_calibration_unavailable", "evaluation_runtime_unavailable",
    ] | None = None


@dataclass(frozen=True, slots=True)
class RuntimeOperationComponentV1:
    """精确原操作实例的宿主执行观察。"""

    unit: str
    service: RuntimeServiceObservationV1
    kind: Literal["operation_task"]


@dataclass(frozen=True, slots=True)
class RuntimeEvaluationPreparationComponentV1:
    """精确评测准备实例的宿主执行观察。"""

    unit: str
    service: RuntimeServiceObservationV1
    kind: Literal["evaluation_preparation"]


@dataclass(frozen=True, slots=True)
class RuntimeContainerComponentV1:
    """本实例在当前节点登记的容器及引擎实际观察到的状态。"""

    unit: str
    state: Literal["created", "running", "paused", "restarting", "removing", "exited", "dead", "missing", "unavailable"]
    container_id: str | None
    kind: Literal["container"]


type RuntimeComponentV1 = (
    RuntimeContainerComponentV1
    | RuntimePersistentComponentV1
    | RuntimeScheduledComponentV1
    | RuntimeOperationComponentV1
    | RuntimeEvaluationPreparationComponentV1
)


@dataclass(frozen=True, slots=True)
class RuntimeCapacityV1:
    """实际知识数据挂载的即时容量及安装策略，不包含上传或聊天配额裁决。"""

    profile: Literal["production", "development_workbench"]
    available_bytes: int | None
    available_inodes: int | None
    tier: RuntimeCapacityTierV1
    thresholds_gib: tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class OciLogRetentionV1:
    """可重建的元数据索引上限；容器轮转也可能缩短实际可查区间。"""

    maximum_age_seconds: int
    maximum_events: int
    kind: Literal["container_index"]


@dataclass(frozen=True, slots=True)
class RuntimeOverviewV1:
    """知识库安装记录、即时进程、容量和日志概况；未知值保留为空，不推断运行组件版本。"""

    observed_at: datetime
    knowledge_installation_source_commit: str | None
    knowledge_installation_run_ref: str | None
    components: list[RuntimeComponentV1]
    capacity: RuntimeCapacityV1 | None
    log_namespace: str
    log_state: LogReadStateV1
    retained_from: datetime | None = None
    retained_until: datetime | None = None
    retention: JournalRetentionPolicyV1 | OciLogRetentionV1 = WORKBENCH_JOURNAL_RETENTION_V1
    knowledge_binding: Literal["configured", "not_configured"] = "not_configured"


@dataclass(frozen=True, slots=True)
class RuntimeDiagnosticExportV1:
    """同一筛选的一页安全事件及轻量概况；有部分结果时保留原因和继续游标。"""

    overview: RuntimeOverviewV1
    logs: RuntimeLogPageV1
    schema_version: Literal[2] = 2


def _is_log_level_v1(value: object) -> TypeGuard[LogLevelV1]:
    """判断值是否属于唯一日志级别闭集。"""

    return isinstance(value, str) and value in _LOG_LEVELS_V1


def _is_log_source_v1(value: object) -> TypeGuard[LogSourceV1]:
    """判断值是否属于唯一日志来源闭集。"""

    return isinstance(value, str) and value in _LOG_SOURCES_V1


def runtime_log_source_v1(unit: str) -> LogSourceV1 | None:
    """仅把安装器管理的固定单元和模板映射为页面来源。"""

    backend_unit, _backend_account = workbench_native_service_v1("backend")
    gateway_unit, _gateway_account = workbench_native_service_v1("gateway")
    fixed: dict[str, LogSourceV1] = {
        backend_unit: "workbench",
        gateway_unit: "https",
    }
    for role, persistent_unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1:
        if not _is_log_source_v1(role):
            raise RuntimeError("知识持久服务角色缺少运行日志来源")
        fixed[persistent_unit] = role
    if unit in fixed:
        return fixed[unit]
    task_prefix = re.escape(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1)
    evaluation_prefix = re.escape(WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1.removesuffix("@"))
    if re.fullmatch(rf"(?:{task_prefix}[a-z-]+|{evaluation_prefix})(?:@[0-9a-f-]{{36}})?\.service", unit):
        return "task"
    return None


_SCHEMA_WORKER_OUTCOMES = SCHEMA_WORKER_ERROR_CODES | {
    "ok", "issues", "cancelled", "schema_worker_failed", "schema_queue_full",
    "schema_queue_timeout", "schema_startup_timeout", "schema_timeout", "schema_exit_timeout",
    "schema_handshake_invalid",
}


def project_workbench_log_metadata_v1(logger: object, message: object) -> dict[str, str] | None:
    """解析工作台自身登记事件的唯一文本闭集，不返回账户引用或自由正文。"""

    if not isinstance(logger, str) or not isinstance(message, str):
        return None
    if logger == "app.application.tools.schema_worker":
        match = re.fullmatch(
            r"schema_worker stage=(?:queue|startup|validation|exit) outcome=([a-z_]{2,40}) "
            r"queue_ms=[0-9]{1,13}\.[0-9]{2} startup_ms=[0-9]{1,13}\.[0-9]{2} "
            r"validation_ms=[0-9]{1,13}\.[0-9]{2} exit_ms=[0-9]{1,13}\.[0-9]{2}",
            message,
        )
        return {"event": "schema_worker"} if match and match[1] in _SCHEMA_WORKER_OUTCOMES else None
    if logger == "business_workbench.security":
        match = re.fullmatch(
            r"(?P<event>workbench_(?:login|logout|sessions_revoked|password_changed)) account_ref=[0-9a-f]{64}"
            r"|(?P<denied>workbench_login_denied) reason=[a-z][a-z0-9_]{1,95}",
            message,
        )
        if match is None:
            return None
        return {"event": match["event"] or match["denied"]}
    if logger == "business_workbench.uploads":
        match = re.fullmatch(
            r"workbench_upload_cleanup_failed upload_ref=(?P<upload_ref>[0-9a-f-]{36}) "
            r"receiver_ref=(?P<receiver_ref>[0-9a-f-]{36}) "
            r"failure_type=[A-Za-z][A-Za-z0-9_]{0,95}",
            message,
        )
        if (match is None or _UUID.fullmatch(match["upload_ref"]) is None
                or _UUID.fullmatch(match["receiver_ref"]) is None):
            return None
        return {"event": "workbench_upload_cleanup_failed"}
    if logger != "business_workbench.knowledge":
        return None
    match = re.fullmatch(
        r"(?P<operation>workbench_knowledge_operation) account_ref=[0-9a-f]{64} "
        r"operation_ref=(?P<ref>[0-9a-f-]{36}) command=(?P<command>[a-z0-9_.]+) state=(?P<state>[a-z_]+)"
        r"|(?P<followup>management_followup_unavailable) operation_ref=(?P<followup_ref>[0-9a-f-]{36})",
        message,
    )
    if match is None:
        return None
    operation_ref = match["ref"] or match["followup_ref"]
    if _UUID.fullmatch(operation_ref) is None:
        return None
    result = {"event": match["operation"] or match["followup"], "operation_ref": operation_ref}
    if match["operation"] is not None:
        result.update(command=match["command"], state=match["state"])
    return result


def project_runtime_log_message_v1(message: object) -> dict[str, Any]:
    """未登记格式只返回分类；已登记格式也仅提取限定字段，不转发自由 message/context。"""

    if not isinstance(message, str) or len(message) > 262_144:
        return {"parse_status": "malformed"}
    try:
        value = loads_strict_json(message)
    except ValueError:
        return {"parse_status": "malformed"} if message.lstrip().startswith(("{", "[")) else {}
    return project_runtime_log_record_v1(value)


def project_runtime_log_record_v1(value: object) -> dict[str, Any]:
    """从已解析的记录提取工作台和支持导出共用的受限字段。"""
    if not isinstance(value, dict):
        return {}
    if is_failure_location_record_v1(value):
        return {"event": "runtime_failure_location", "parse_status": "registered", "level": "error",
                "locations": [RuntimeFailurePositionV1(**item) for item in value["causes"]]}
    if "logger" in value and not isinstance(value["logger"], str):
        return {}
    result: dict[str, Any] = {}
    context: Mapping[str, object] = {}
    machine: dict[str, object] | None = None
    if is_runtime_phase_record_v1(value):
        result.update(event="runtime_phase", phase=value["phase"])
        result["level"] = {"failed": "error", "unknown": "warning"}.get(value["state"], "info")
        context = value
    elif (identity := third_party_log_identity_v1(value.get("logger"))) is not None:
        try:
            require_third_party_metadata_v1(value)
        except ValueError:
            return {"parse_status": "malformed"}
        result["event"] = identity[1]
    elif value.get("logger") == "app.observability.diagnostic":
        event = value.get("event_name")
        if not isinstance(event, str) or event not in REGISTERED_RUNTIME_EVENTS_V1:
            return {}
        result["event"] = event
        raw_context = value.get("context")
        context = raw_context if isinstance(raw_context, dict) else {}
        if event == DiagnosticEventName.OCR_PHASE:
            try:
                ocr = read_ocr_diagnostic_v1(value)
            except (TypeError, ValueError):
                return {"parse_status": "malformed"}
            result.update(ocr=ocr, phase=ocr.phase, state=value["status"], reason=ocr.reason,
                          duration_ms=ocr.duration_ms, level=diagnostic_event_level_v1(event, value["status"], context))
        elif event in HTTP_BACKEND_EVENT_RELATIONS or event in OPERATION_EVENT_RELATIONS:
            machine = diagnostic_http_fields_v1(value)
            if machine is None:
                return {"parse_status": "malformed"}
            context = machine
            expected_level = expected_http_event_level_v1(machine)
            if expected_level is None:
                return {"parse_status": "malformed"}
            result["level"] = expected_level
        elif isinstance(value.get("status"), str):
            result["level"] = diagnostic_event_level_v1(event, value["status"], context)
            end_reason = context.get("end_reason")
            if (event == DiagnosticEventName.TASK_ANSWER_STREAM and isinstance(end_reason, str)
                    and end_reason in ANSWER_STREAM_END_REASONS):
                result["end_reason"] = end_reason
        if isinstance(value.get("status"), str):
            for key in ("span_id", "parent_span_id"):
                if is_safe_trace_reference(context.get(key)):
                    result[key] = context[key]
    elif (workbench := project_workbench_log_metadata_v1(value.get("logger"), value.get("message"))) is not None:
        result["event"] = workbench["event"]
        context = workbench
    elif is_uvicorn_request_warning_v1(value):
        result["event"] = "uvicorn_invalid_http_request"
    elif value.get("logger") == "uvicorn.error" and value.get("message") in (
        "runtime_exception", "runtime_error_details_withheld",
    ):
        result["event"] = "runtime_exception"
        if value["message"] == "runtime_error_details_withheld":
            result["level"] = "error"
    elif is_task_failure_receipt_v1(value):
        result.update(event="task_failure", state="failed", reason=value["failure_code"], level="error")
    else:
        return {}
    result["parse_status"] = "registered"
    if isinstance(value.get("level"), str) and value["level"] in {"debug", "info", "warning", "error", "critical"}:
        result["level"] = stronger_log_level_v1(value["level"], result.get("level") or value["level"])
        if value["level"] != result["level"]:
            result["recorded_level"] = value["level"]
    trace = value.get("trace_id")
    if is_safe_trace_reference(trace):
        result["trace_id"] = trace
    for name, pattern in (("operation_ref", _UUID), ("task_ref", _UUID),
                           ("agent_task_ref", _AGENT_TASK), ("step_ref", _STEP), ("invocation_ref", _INVOCATION)):
        member = context.get(name) or value.get(name)
        if isinstance(member, str) and pattern.fullmatch(member):
            result[name] = member
    state = context.get("state") or value.get("state") or value.get("status")
    if isinstance(state, str) and state in _STATES:
        result["state"] = state
    for name in ("duration_ms", "http_status", "upstream_http_status", "round_number"):
        member = context.get(name)
        if type(member) is int and 0 <= member <= 2**53 - 1:
            result[name] = member
    if result["event"] == DiagnosticEventName.UPSTREAM_HTTP_RESPONSE.value:
        upstream_status = context.get("status_code")
        if type(upstream_status) is int and 100 <= upstream_status <= 599:
            result["upstream_http_status"] = upstream_status
    if machine is not None and isinstance(context.get("error_code"), str):
        result["error_code"] = context["error_code"]
    stage = context.get("phase") or context.get("failure_stage")
    if isinstance(stage, str) and (
        stage in RUNTIME_PHASES_V1 | HTTP_FAILURE_STAGE_VALUES | {"unhandled"}
        or result["event"] == DiagnosticEventName.MODEL_GATEWAY_PHASE.value and stage in ModelGatewayPhase
        or result["event"] == DiagnosticEventName.TASK_ANSWER_STREAM.value
        and stage in {"first_publish", "summary", "transport_summary"}
    ):
        result["phase"] = stage
    reason = context.get("reason") or context.get("failure_reason") or context.get("error_code")
    if isinstance(reason, str) and reason in STRUCTURED_FAILURE_REASON_VALUES | RUNTIME_PHASE_REASONS_V1:
        result["reason"] = reason
    if is_task_authorization_failure_v1(value):
        result["phase"] = context["phase"]
        result["reason"] = context.get("reason_code", context["failure_code"])
        if "object_ref" in context:
            result["agent_task_ref"] = context["object_ref"]
    if is_task_authorization_measurement_v1(value):
        result["phase"] = context["phase"]
        if "reason_code" in context:
            result["reason"] = context["reason_code"]
        result["agent_task_ref"] = context["object_ref"]
        result["round_number"] = int(str(context["execution_ref"]).rsplit(".", 1)[1])
        result["authorization_metrics"] = {
            name: context[name] for name in KNOWLEDGE_READ_METRICS | {"attempt_count", "measurement_version"}
        }
    for name in (
        "material_state", "knowledge_state", "model_action",
    ):
        member = context.get(name)
        allowed = STRUCTURED_LOG_CLOSED_STRING_VALUES.get(name)
        if isinstance(member, str) and allowed is not None and member in allowed:
            result[name] = member
    exception = value.get("exception")
    if isinstance(exception, dict) and isinstance(exception.get("traceback"), str):
        try:
            location = loads_strict_json(exception["traceback"])
        except ValueError:
            location = None
        if is_failure_location_record_v1(location):
            result["locations"] = [RuntimeFailurePositionV1(**item) for item in location["causes"]]
    return result


def project_source_runtime_log_message_v1(
    message: object, *, source: LogSourceV1, process_name: object,
    caddy_config_file: str = "/etc/caddy/Caddyfile", caddy_storage: str = "FileStorage:/data/caddy",
    caddy_upstream: str | None = None, caddy_certificate_digests: tuple[str, ...] = (),
) -> dict[str, Any]:
    """先绑定安装单元与实际进程，再投影安全字段；自由正文始终留在原日志中。"""

    if not isinstance(message, str) or len(message) > 262_144:
        return {"parse_status": "malformed"}
    if (source in _PERSISTENT_LOG_SOURCE_ROLES_V1 and process_name == "docker"
            and message == _PERSISTENT_CONTAINER_NAMES_V1[source]):
        return {"event": "docker_container_name", "parse_status": "registered", "level": "info"}
    if source in {"qdrant", "postgres"}:
        if process_name != "docker":
            return {}
        if source == "qdrant" and (message.rstrip() in _QDRANT_GREETING_LINES
                                   or _QDRANT_GREETING_VERSION.fullmatch(message)):
            return {"event": "qdrant_greeting", "parse_status": "registered", "level": "info"}
        match = (_QDRANT_PREFIX if source == "qdrant" else _POSTGRES_PREFIX).match(message)
        if match is None:
            return {}
        level = _EXTERNAL_LEVELS[match[1]]
        tail = message[match.end():].strip()
        if (source == "qdrant" and tail == "qdrant::startup: Failed to create init file indicator: "
                "failed to create file `.qdrant-initialized`: Read-only file system (os error 30)"):
            return {"event": "qdrant_initialization_marker_failed", "parse_status": "registered",
                    "level": stronger_log_level_v1(level, "warning"), "errno": 30}
        if source == "postgres" and re.fullmatch(
            r'pg_hba\.conf rejects connection for host "[0-9a-fA-F:.]+", user "[a-z_][a-z0-9_]{0,62}", '
            r'database "[a-z_][a-z0-9_]{0,62}", (?:no encryption|SSL encryption)', tail,
        ):
            return {"event": "postgres_hba_connection_rejected", "parse_status": "registered",
                    "level": stronger_log_level_v1(level, "error")}
        return {"level": level}
    if source in {"tei", "https"}:
        if process_name != ("docker" if source == "tei" else "caddy"):
            return {}
    elif source == "workbench":
        if process_name not in ("python", "(python)"):
            return {}
    elif source == "task":
        if process_name not in ("python", "(python)", "kbctl-launch", "docker"):
            return {}
    else:
        return {}
    try:
        value = loads_strict_json(message)
    except ValueError:
        return {"parse_status": "malformed"} if message.lstrip().startswith(("{", "[")) else {}
    if not isinstance(value, dict):
        return {"parse_status": "malformed"}
    if source in {"tei", "https"}:
        raw_level = value.get("level")
        external_level = _EXTERNAL_LEVELS.get(raw_level) if isinstance(raw_level, str) else None
        if source == "tei":
            complete = (
                frozenset(value) in _TEI_KEYS and raw_level in {"TRACE", "DEBUG", "INFO", "WARN", "ERROR"}
                and isinstance(value.get("timestamp"), str)
                and isinstance(value.get("target"), str)
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:.-]{0,100}", value["target"]) is not None
                and isinstance(value.get("message"), str)
                and type(value.get("line_number")) is int
            )
        else:
            try:
                return project_caddy_metadata_v1(
                    value, config_file=caddy_config_file, storage=caddy_storage, upstream=caddy_upstream,
                    certificate_digests=caddy_certificate_digests,
                )
            except ValueError as error:
                if str(error) != "application_gateway_log_schema_unregistered":
                    return {"parse_status": "malformed",
                            **({"level": external_level} if external_level is not None else {})}
                return {"level": external_level} if external_level is not None else {}
            except (TypeError, KeyError, OverflowError):
                return {"parse_status": "malformed",
                        **({"level": external_level} if external_level is not None else {})}
        if complete:
            if value["message"] == "Invalid hostname, defaulting to 0.0.0.0":
                return {"event": "tei_hostname_fallback", "parse_status": "registered",
                        "level": stronger_log_level_v1(external_level or "unknown", "warning")}
            return {"level": external_level}
        return {"parse_status": "malformed", **({"level": external_level} if external_level is not None else {})} \
            if frozenset(value) in _TEI_KEYS else {"level": external_level} if external_level is not None else {}
    projected = project_runtime_log_record_v1(value)
    if projected.get("parse_status") == "malformed":
        return projected
    if projected.get("parse_status") == "registered":
        event = projected.get("event")
        if source == "task" and event not in {"runtime_phase", "runtime_failure_location", "task_failure"}:
            return {}
        if source == "workbench" and event == "task_failure":
            return {}
        return projected
    if source == "workbench" and value.get("logger") == "uvicorn.error":
        text = value.get("message")
        if (
            set(value) == {"timestamp", "level", "logger", "message"}
            and value.get("level") == "info" and isinstance(value.get("timestamp"), str)
            and isinstance(text, str)
            and (text in UVICORN_LIFECYCLE_MESSAGES_V1 or _UVICORN_PROCESS.fullmatch(text)
                 or _UVICORN_LISTEN.fullmatch(text))
        ):
            return {"event": "service_lifecycle", "parse_status": "registered", "level": "info"}
    if source == "task" and set(value) == {"failure_code"} and is_task_failure_code_v1(value["failure_code"]):
        return {"event": "task_failure", "parse_status": "registered", "level": "error",
                "state": "failed", "reason": value["failure_code"]}
    if "logger" in value and not isinstance(value["logger"], str):
        return {"parse_status": "malformed"}
    return {}
