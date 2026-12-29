"""统一证据查询的宿主只读来源适配器。

每个适配器只读取一个登记来源。stdout trace 明细保留凭据脱敏后的完整诊断事件；PostgreSQL 与 release
来源只投影其事务职责允许的字段和聚合。来源损坏只产生固定错误码。
"""

from __future__ import annotations

import asyncio
import heapq
import re
import stat
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final, get_args

from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES, DeploymentServiceRole
from agent_contracts.deployment.storage.generation import StorageGenerationStateProjection, StoragePhase
from agent_contracts.foundation.references import (
    is_safe_trace_reference,
    is_structured_log_reference,
)
from agent_contracts.observability.audit import (
    AUDIT_RETENTION_SECONDS,
    AccountAction,
    BusinessAuditEventType,
    BusinessAuditResult,
    RequestedScopeComparison,
)
from agent_contracts.observability.diagnostics import sanitize_diagnostic_value
from agent_contracts.observability.http import (
    DEPLOYMENT_LOG_EVENT_SCHEMA,
    HTTP_EDGE_REQUEST_COMPLETED_EVENT,
    HttpDirection,
)
from agent_contracts.workbench_operations import CONVERSATION_AUDIT_OPERATIONS
from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding
from deploy.evidence_contracts import (
    EVIDENCE_EMISSION_GUARANTEE,
    MAX_EVIDENCE_DETAIL_BYTES,
    EvidenceRequest,
    evidence_utc_text,
    is_evidence_safe_reference,
    normalize_evidence_rfc3339_timestamp,
    source_status_document,
)
from deploy.evidence_metrics import WindowMetrics
from deploy.json_contract import canonical_json_bytes
from host_filesystem.path_safety import has_redirect_path_component
from scripts.common.generated_documents import RELEASE_MANIFEST_PATH
from scripts.common.release_identity import load_release_identity

if TYPE_CHECKING:
    from app.infrastructure.postgres import PostgresProfile

_POSTGRES_QUERY_SECONDS: Final[float] = 2.0
_SAFE_CODE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ACCOUNT_AUDIT_EVENT_VALUES: Final[frozenset[str]] = frozenset(get_args(AccountAction.__value__))
_BUSINESS_AUDIT_EVENT_VALUES: Final[frozenset[str]] = frozenset(item.value for item in BusinessAuditEventType)
_BUSINESS_AUDIT_RESULT_VALUES: Final[frozenset[str]] = frozenset(item.value for item in BusinessAuditResult)
_REQUESTED_SCOPE_COMPARISON_VALUES: Final[frozenset[str]] = frozenset(item.value for item in RequestedScopeComparison)

RELEASE_EVIDENCE_SOURCE_NAME: Final[str] = "release_identity"
ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME: Final[str] = "account_postgres"
CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME: Final[str] = "conversation_postgres"
POSTGRES_EVIDENCE_SOURCE_NAMES: Final[tuple[str, ...]] = (
    ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME,
    CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME,
)


class EvidenceSourceError(RuntimeError):
    """携带稳定码且不保留底层路径、SQL 或记录原文的来源错误。"""

    def __init__(self, code: str) -> None:
        """保存固定来源错误码。

        参数:
            code（str）表示可进入机器来源状态且不包含路径或异常原文的稳定分类码。

        异常:
            ValueError: 错误码不符合安全短引用形态时抛出。
        """

        if _SAFE_CODE_PATTERN.fullmatch(code) is None:
            raise ValueError("证据来源错误码非法")
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class EvidenceSourceResult:
    """一个来源完成安全投影后的事件、聚合和读取状态。"""

    name: str
    status: Mapping[str, object]
    events: tuple[Mapping[str, object], ...] = ()
    aggregate: Mapping[str, object] | None = None
    detail_truncated: bool = False
    window_status: Mapping[str, object] | None = None


def unavailable_source(name: str, code: str, *, disabled: bool = False) -> EvidenceSourceResult:
    """构造不携带异常原文的不可用或关闭来源。

    参数:
        name（str）表示固定证据来源名称。
        code（str）表示调用方已归类的稳定不可用或关闭原因。
        disabled（bool）表示来源由配置关闭；为假时表示本应可用但读取失败。

    返回:
        EvidenceSourceResult: 计数为零且不包含底层异常、路径或原始记录的来源结果。
    """

    return EvidenceSourceResult(
        name=name,
        status=source_status_document("disabled" if disabled else "unavailable", code=code),
        aggregate={"count": 0, "by_kind": {}},
    )


def _retention_aware_status(
    *,
    request: EvidenceRequest,
    coverage_since: datetime,
    scanned: int,
    matched: int,
    retention_code: str,
    source_truncated: bool = False,
    truncated_code: str | None = None,
) -> Mapping[str, object]:
    """用来源真实清理起点和读取缺口构造单一完整性状态。

    参数:
        request（EvidenceRequest）表示当前统一查询窗口。
        coverage_since（datetime）表示按该来源实际清理语义计算的最早可承诺时刻。
        scanned（int）表示来源实际检查的记录数量。
        matched（int）表示当前 trace 或窗口口径命中的记录数量。
        retention_code（str）表示查询早于覆盖起点时使用的稳定码。
        source_truncated（bool）表示明细读取上限已使部分匹配记录未返回。
        truncated_code（str | None）表示读取截断对应的稳定码。

    返回:
        Mapping[str, object]: 完整时为 ``complete``；任一缺口时为带优先稳定码和
        ``truncated=true`` 的 ``partial`` 状态。

    异常:
        ValueError: 覆盖起点无时区，或不完整状态没有对应稳定码时抛出。

    完整性:
        读取截断优先于保留缺口选择单一公开码，任一条件都会阻止来源宣称完整。
        无效审计行由来源适配器整体拒绝，不进入本状态投影。
    """

    if coverage_since.tzinfo is None or coverage_since.utcoffset() is None:
        raise ValueError("evidence 保留起点必须携带时区")
    retention_gap = request.since < coverage_since.astimezone(UTC)
    if source_truncated:
        code = truncated_code
    elif retention_gap:
        code = retention_code
    else:
        code = None
    incomplete = source_truncated or retention_gap
    if incomplete and code is None:
        raise ValueError("不完整 evidence 来源必须提供稳定原因码")
    return source_status_document(
        "partial" if incomplete else "complete",
        code=code,
        scanned=scanned,
        matched=matched,
        truncated=incomplete,
    )


def collect_release_identity_source(
    *,
    active_release: Path | None,
    registration: Mapping[str, object],
    storage_state: StorageGenerationStateProjection | None,
    deadline: float | None = None,
) -> tuple[EvidenceSourceResult, Mapping[str, object] | None]:
    """读取活动 release 声明身份并合并已经闭合的部署登记摘要。

    参数:
        active_release（Path | None）表示控制面登记的活动 release 根；缺失时来源不可用。
        registration（Mapping[str, object]）表示发布登记一致性的安全投影输入。
        storage_state（StorageGenerationStateProjection | None）表示当前存储阶段、revision 与 Schema。
        deadline（float | None）表示可选全局单调时钟截止点。

    返回:
        tuple[EvidenceSourceResult, Mapping[str, object] | None]: 成功时返回完整来源状态和无秘密发布
            文档；路径、声明或登记不合法时返回不可用状态与 ``None``。

    安全:
        release 路径必须是无链接规范目录；只公开声明版本、登记结论及存储 Schema。知识库子合同
        由知识库版本包拥有；实际模型 provider 只能由本次运行的私有配置与调用证据证明。
    """

    _check_deadline(deadline)
    if active_release is None:
        return unavailable_source(RELEASE_EVIDENCE_SOURCE_NAME, "ACTIVE_RELEASE_UNAVAILABLE"), None
    try:
        release_root = _canonical_directory(active_release)
        identity = load_release_identity(
            release_root / RELEASE_MANIFEST_PATH,
            repository_root=release_root,
        )
        release_id = release_root.name
        if not is_evidence_safe_reference(release_id):
            raise ValueError
        projected_registration = _registration_projection(registration)
        storage = _storage_projection(storage_state)
        _check_deadline(deadline)
    except (OSError, TypeError, ValueError):
        return unavailable_source(RELEASE_EVIDENCE_SOURCE_NAME, "RELEASE_IDENTITY_UNAVAILABLE"), None
    document: dict[str, object] = {
        "release_id": release_id,
        "release_version": identity.release_version,
        "identity_schema": identity.module_versions.identity_schema,
        "upload_schema": identity.module_versions.upload_schema,
        "ocr_schema": identity.module_versions.ocr_schema,
        "conversation_schema": identity.module_versions.conversation_schema,
        "knowledge_base_contract": identity.module_versions.knowledge_base_contract,
        "registration": projected_registration,
        "storage": storage,
    }
    return (
        EvidenceSourceResult(
            name=RELEASE_EVIDENCE_SOURCE_NAME,
            status=source_status_document("complete", scanned=1, matched=1),
            aggregate={"count": 1, "by_kind": {RELEASE_EVIDENCE_SOURCE_NAME: 1}},
        ),
        document,
    )


def collect_stdout_source(
    *,
    role: DeploymentServiceRole,
    documents: Iterable[Mapping[str, object]],
    request: EvidenceRequest,
    collection_limit: int,
    detail_maximum_bytes: int = MAX_EVIDENCE_DETAIL_BYTES,
    deadline: float | None = None, release_segments: list[dict[str, object]] | None = None,
) -> EvidenceSourceResult:
    """把现有 Docker 日志安全文档收窄为统一事件。

    参数:
        role（DeploymentServiceRole）表示当前读取的登记服务角色，必须与每条日志文档一致。
        documents（Iterable[Mapping[str, object]]）表示日志治理入口逐条形成的有界安全文档流。
        request（EvidenceRequest）表示窗口、trace 与最终明细数量合同。
        collection_limit（int）表示本次 Docker tail 上限，用于判断可见日志是否已达采集边界。
        detail_maximum_bytes（int）表示当前调用允许在内存中保留的完整 trace 事件数组规范 JSON
            字节数；默认使用统一 evidence 明细固定预算。
        deadline（float | None）表示可选全局单调时钟截止点。

    返回:
        EvidenceSourceResult: 同时含全窗口聚合、trace 事件和 stdout 可见时间边界的来源结果。

    异常:
        EvidenceSourceError: 全局采集预算耗尽时抛出。

    边界:
        Docker 轮转无法被本次读取证明不存在，因此 stdout 始终以 best-effort ``partial`` 公开。
        单条文档的 Schema、服务角色、时间或安全投影无效时整条丢弃，不会回显或
        尝试修复原字段；来源保留其他合法记录并明确标记不完整。
    """

    if role not in DEPLOYMENT_SERVICE_ROLES:
        raise ValueError("stdout evidence 服务职责未登记")
    source_name = f"stdout.{role}"
    if type(collection_limit) is not int or collection_limit < 1:
        raise ValueError("stdout 采集数量上限必须是正整数")
    if type(detail_maximum_bytes) is not int or detail_maximum_bytes < 2:
        raise ValueError("trace 明细字节上限必须至少容纳空数组")
    detail_events: list[tuple[datetime, int, Mapping[str, object], int]] = []
    detail_event_bytes = 2  # []
    detail_bytes_truncated = False
    counts: Counter[str] = Counter()
    any_truncated = False
    invalid_event_observed = False
    earliest_visible: datetime | None = None
    latest_visible: datetime | None = None
    release_metrics: dict[str | None, WindowMetrics] = {}
    scanned = 0
    trace_matches = 0
    for document in documents:
        scanned += 1
        # deadline 属于整个来源的读取边界，不得被单条坏记录容错吞掉。
        _check_deadline(deadline)
        try:
            raw_event = document.get("event") if isinstance(document, Mapping) else None
            if (
                not isinstance(document, Mapping)
                or document.get("schema") != DEPLOYMENT_LOG_EVENT_SCHEMA
                or document.get("service") != role
                or not isinstance(document.get("docker_timestamp"), str)
                or not isinstance(raw_event, Mapping)
                or type(document.get("truncated")) is not bool
            ):
                raise EvidenceSourceError("STDOUT_EVENT_INVALID")
            occurred_at = _normalized_timestamp(document["docker_timestamp"])
            timestamp = _validate_stdout_event(raw_event, role)
        except EvidenceSourceError as exc:
            if exc.code not in {"STDOUT_EVENT_INVALID", "EVIDENCE_TIMESTAMP_INVALID"}:
                raise
            invalid_event_observed = True
            continue
        trace_id = raw_event.get("trace_id")
        if not request.since <= occurred_at <= request.until:
            continue
        earliest_visible = occurred_at if earliest_visible is None else min(earliest_visible, occurred_at)
        latest_visible = occurred_at if latest_visible is None else max(latest_visible, occurred_at)
        kind = raw_event.get("event_name")
        if not isinstance(kind, str):
            kind = "container.output"
        counts[kind] += 1
        assigned = document.get("release_id")
        release_id = (assigned if isinstance(assigned, str) and is_evidence_safe_reference(assigned, maximum=256)
                      else None)
        if release_id not in release_metrics:
            release_metrics[release_id] = WindowMetrics()
        release_metrics[release_id].observe(raw_event)
        if request.trace_id is not None and trace_id == request.trace_id:
            details = sanitize_diagnostic_value(raw_event)
            assert isinstance(details, dict)
            if timestamp is not None:
                details["timestamp"] = evidence_utc_text(timestamp)
            if _stdout_metadata_value(raw_event, "http_status") == 202:
                details["http_disposition"] = "accepted"
            event: dict[str, object] = {
                "source": source_name,
                "occurred_at": evidence_utc_text(occurred_at),
                "service": role,
                "kind": kind,
                "details": details,
                "trace_id": trace_id,
            }
            if release_id is not None:
                event["release_id"] = release_id
            trace_matches += 1
            item_size = len(canonical_json_bytes(event))
            heapq.heappush(detail_events, (occurred_at, trace_matches, event, item_size))
            detail_event_bytes += item_size + int(len(detail_events) > 1)
            while len(detail_events) > request.limit or detail_event_bytes > detail_maximum_bytes:
                byte_budget_exceeded = detail_event_bytes > detail_maximum_bytes
                _removed_at, _removed_order, _removed_event, removed_size = heapq.heappop(detail_events)
                detail_event_bytes -= removed_size + int(bool(detail_events))
                detail_bytes_truncated = detail_bytes_truncated or byte_budget_exceeded
        any_truncated = any_truncated or bool(document["truncated"])
    metrics = WindowMetrics()
    for group in release_metrics.values():
        metrics.merge(group)
    total = sum(counts.values())
    bounded_details = tuple(item[2] for item in sorted(detail_events))
    clipped = trace_matches > len(bounded_details)
    retention_cap_reached = scanned >= collection_limit
    if invalid_event_observed:
        code = "STDOUT_EVENT_INVALID"
    elif any_truncated:
        code = "STDOUT_EVENT_TRUNCATED"
    elif retention_cap_reached:
        code = "STDOUT_RETENTION_GAP_OBSERVED"
    else:
        # ``docker logs --since`` 无法证明轮转前没有记录；即使本次不足 tail，也只能声明 best effort。
        code = "STDOUT_RETENTION_GAP_UNKNOWN"
    visibility: dict[str, object] = {
        "requested_since": request.since_text,
        "requested_until": request.until_text,
        "earliest_visible": evidence_utc_text(earliest_visible) if earliest_visible is not None else None,
        "latest_visible": evidence_utc_text(latest_visible) if latest_visible is not None else None,
        "rotation_gap": "observed" if retention_cap_reached else "unknown",
        "emission_guarantee": EVIDENCE_EMISSION_GUARANTEE,
    }
    if release_segments is not None:
        visibility["release_segments"] = release_segments
        if any(segment["state"] != "read" for segment in release_segments):
            code = "STDOUT_RELEASE_COVERAGE_GAP"
    source_truncated = invalid_event_observed or any_truncated or retention_cap_reached
    window_status = source_status_document(
        "partial",
        code=code,
        scanned=scanned,
        matched=total,
        truncated=source_truncated,
    )
    return EvidenceSourceResult(
        name=source_name,
        status=source_status_document(
            "partial",
            code=code,
            scanned=scanned,
            matched=trace_matches if request.trace_id is not None else total,
            truncated=source_truncated,
        ),
        events=bounded_details,
        aggregate={
            "count": total,
            "by_kind": dict(sorted(counts.items())),
            "visibility": visibility, "metrics": {**metrics.document(), "by_release": {
                release: group.document()["series"] for release, group in release_metrics.items() if release is not None
            }},
        },
        detail_truncated=clipped or detail_bytes_truncated,
        window_status=window_status,
    )


def collect_account_postgres_source(
    database: PostgresProfile,
    *,
    request: EvidenceRequest,
    coverage_since: datetime,
    retention_seconds: int,
    deadline: float | None = None,
) -> EvidenceSourceResult:
    """按账号操作发生时间读取审计，仅按指定追踪号返回脱敏详情。"""
    from app.infrastructure.postgres import utc_microseconds

    source = ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME
    if type(retention_seconds) is not int or retention_seconds != AUDIT_RETENTION_SECONDS:
        raise EvidenceSourceError("ACCOUNT_AUDIT_RETENTION_INVALID")
    candidate_sql = """
        SELECT COUNT(*) AS candidate_count FROM wb_identity.account_audit
         WHERE occurred_at BETWEEN %s AND %s
    """
    candidate_parameters = (utc_microseconds(request.since), utc_microseconds(request.until))
    summary_sql = """
        SELECT action AS event_type, COUNT(*) AS event_count FROM wb_identity.account_audit
         WHERE occurred_at BETWEEN %s AND %s
         GROUP BY action ORDER BY action
    """
    summary_parameters = candidate_parameters
    if request.trace_id is None:
        candidate_rows, rows = _query_postgres_batch(
            database,
            (
                (candidate_sql, candidate_parameters),
                (summary_sql, summary_parameters),
            ),
            deadline=deadline,
        )
        scanned = _audit_candidate_count(candidate_rows, code="ACCOUNT_AUDIT_ROW_INVALID")
        total, by_kind = _account_aggregate(rows, deadline=deadline)
        if total > scanned:
            raise EvidenceSourceError("ACCOUNT_AUDIT_ROW_INVALID")
        status = _retention_aware_status(
            request=request,
            coverage_since=coverage_since,
            scanned=scanned,
            matched=total,
            retention_code="ACCOUNT_AUDIT_RETENTION_GAP",
        )
        return EvidenceSourceResult(
            name=source,
            status=status,
            aggregate={"count": total, "by_kind": by_kind},
            window_status=status,
        )

    detail_sql = """
        SELECT audit_ref, action AS event_type, trace_id, occurred_at AS created_at
          FROM wb_identity.account_audit
         WHERE trace_id = %s AND occurred_at BETWEEN %s AND %s
         ORDER BY occurred_at DESC, audit_ref DESC
         LIMIT %s
    """
    candidate_rows, summary_rows, rows = _query_postgres_batch(
        database,
        (
            (candidate_sql, candidate_parameters),
            (summary_sql, summary_parameters),
            (
                detail_sql,
                (
                    request.trace_id,
                    utc_microseconds(request.since),
                    utc_microseconds(request.until),
                    request.limit + 1,
                ),
            ),
        ),
        deadline=deadline,
    )
    scanned = _audit_candidate_count(candidate_rows, code="ACCOUNT_AUDIT_ROW_INVALID")
    total, by_kind = _account_aggregate(summary_rows, deadline=deadline)
    if total > scanned:
        raise EvidenceSourceError("ACCOUNT_AUDIT_ROW_INVALID")
    clipped = len(rows) > request.limit
    selected = list(reversed(rows[: request.limit]))
    events: list[Mapping[str, object]] = []
    for row in selected:
        _check_deadline(deadline)
        trace_id = _safe_ref(
            row["trace_id"],
            "ACCOUNT_AUDIT_ROW_INVALID",
            field_name="trace_id",
        )
        if trace_id != request.trace_id:
            raise EvidenceSourceError("ACCOUNT_AUDIT_ROW_INVALID")
        event_type = _safe_code(row["event_type"], "ACCOUNT_AUDIT_ROW_INVALID")
        if event_type not in _ACCOUNT_AUDIT_EVENT_VALUES:
            raise EvidenceSourceError("ACCOUNT_AUDIT_ROW_INVALID")
        audit_ref = _safe_ref(
            "aa_" + str(row["audit_ref"]),
            "ACCOUNT_AUDIT_ROW_INVALID",
            field_name="audit_ref",
        )
        occurred_at = _postgres_timestamp(row["created_at"])
        if not request.since <= occurred_at <= request.until:
            raise EvidenceSourceError("ACCOUNT_AUDIT_ROW_INVALID")
        events.append(
            {
                "source": source,
                "occurred_at": evidence_utc_text(occurred_at),
                "service": "backend",
                "kind": f"account.{event_type}",
                "trace_id": trace_id,
                "details": {
                    "audit_ref": audit_ref,
                    "event_type": event_type,
                },
            }
        )
    detail_status = _retention_aware_status(
        request=request,
        coverage_since=coverage_since,
        scanned=scanned,
        matched=len(selected),
        retention_code="ACCOUNT_AUDIT_RETENTION_GAP",
        source_truncated=clipped,
        truncated_code="ACCOUNT_AUDIT_DETAIL_TRUNCATED",
    )
    window_status = _retention_aware_status(
        request=request,
        coverage_since=coverage_since,
        scanned=scanned,
        matched=total,
        retention_code="ACCOUNT_AUDIT_RETENTION_GAP",
    )
    return EvidenceSourceResult(
        name=source,
        status=detail_status,
        events=tuple(events),
        aggregate={"count": total, "by_kind": by_kind},
        detail_truncated=clipped,
        window_status=window_status,
    )


def collect_conversation_postgres_source(
    database: PostgresProfile,
    *,
    request: EvidenceRequest,
    coverage_since: datetime,
    retention_seconds: int,
    deadline: float | None = None,
) -> EvidenceSourceResult:
    """只读查询 conversation PostgreSQL 内的业务审计安全投影。

    参数:
        database（PostgresProfile）表示从活动存储绑定派生的 conversation 只读职责连接配置。
        request（EvidenceRequest）表示窗口、可选 trace 与明细上限。
        coverage_since（datetime）表示按查询统一采集时刻计算的精确保留起点。
        retention_seconds（int）表示活动配置冻结的业务审计固定保留秒数，用于消费既有
            ``retention_expires_at`` 索引形成有界候选集。
        deadline（float | None）表示可选全局单调时钟截止点。

    返回:
        EvidenceSourceResult: 窗口业务结果聚合，以及可选 trace 的操作、状态和审计引用明细。

    异常:
        EvidenceSourceError: 文件、PostgreSQL 快照、操作目录引用、审计字段或 deadline 无效时抛出。

    安全:
        只公开操作目录键与闭集裁决维度，不返回主体、组织、token 或业务对象原始引用。
    """

    from app.infrastructure.postgres import utc_microseconds

    source = CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME
    expiry_since, expiry_until = _retention_expiry_window(
        request,
        retention_seconds=retention_seconds,
    )
    candidate_sql = """
        SELECT COUNT(*) AS candidate_count
          FROM app_core.business_audit_events
         WHERE retention_expires_at >= %s AND retention_expires_at <= %s
    """
    candidate_parameters = (expiry_since, expiry_until)
    summary_sql = """
        SELECT event_type, result, COALESCE(error_code, 'none') AS error_code,
               COUNT(*) AS event_count
          FROM app_core.business_audit_events
         WHERE retention_expires_at >= %s AND retention_expires_at <= %s
           AND created_at >= %s
           AND created_at <= %s
         GROUP BY event_type, result, COALESCE(error_code, 'none')
         ORDER BY event_type, result, error_code
    """
    summary_parameters = (
        expiry_since,
        expiry_until,
        utc_microseconds(request.since),
        utc_microseconds(request.until),
    )
    queue_sql = ("SELECT COUNT(*) FILTER (WHERE state='queued') AS queued, "
                 "COUNT(*) FILTER (WHERE state='running') AS running "
                 "FROM app_core.agent_tasks WHERE state IN ('queued','running')")
    if request.trace_id is None:
        queue, candidate_rows, rows = _query_postgres_batch(
            database,
            (
                (queue_sql, ()), (candidate_sql, candidate_parameters),
                (summary_sql, summary_parameters),
            ),
            deadline=deadline,
        )
        scanned = _audit_candidate_count(
            candidate_rows,
            code="BUSINESS_AUDIT_ROW_INVALID",
        )
        total, by_kind = _conversation_aggregate(rows, deadline=deadline)
        if total > scanned:
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        status = _retention_aware_status(
            request=request,
            coverage_since=coverage_since,
            scanned=scanned,
            matched=total,
            retention_code="BUSINESS_AUDIT_RETENTION_GAP",
        )
        return EvidenceSourceResult(
            name=source,
            status=status,
            aggregate={"count": total, "by_kind": by_kind, "current_task_queue": dict(queue[0])},
            window_status=status,
        )

    detail_sql = """
        SELECT audit_ref, event_type, result, operation_id, trace_id,
               error_code, http_status, requested_scope_state, created_at
          FROM app_core.business_audit_events
         WHERE trace_id = %s
           AND retention_expires_at >= %s AND retention_expires_at <= %s
           AND created_at >= %s
           AND created_at <= %s
         ORDER BY created_at DESC, audit_ref DESC
         LIMIT %s
    """
    queue, candidate_rows, summary_rows, rows = _query_postgres_batch(
        database,
        (
            (queue_sql, ()), (candidate_sql, candidate_parameters),
            (summary_sql, summary_parameters),
            (
                detail_sql,
                (
                    request.trace_id,
                    expiry_since,
                    expiry_until,
                    utc_microseconds(request.since),
                    utc_microseconds(request.until),
                    request.limit + 1,
                ),
            ),
        ),
        deadline=deadline,
    )
    scanned = _audit_candidate_count(
        candidate_rows,
        code="BUSINESS_AUDIT_ROW_INVALID",
    )
    total, by_kind = _conversation_aggregate(summary_rows, deadline=deadline)
    if total > scanned:
        raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
    clipped = len(rows) > request.limit
    selected = list(reversed(rows[: request.limit]))
    events: list[Mapping[str, object]] = []
    for row in selected:
        _check_deadline(deadline)
        trace_id = _safe_ref(
            row["trace_id"],
            "BUSINESS_AUDIT_ROW_INVALID",
            field_name="trace_id",
        )
        if trace_id != request.trace_id:
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        event_type = _safe_code(row["event_type"], "BUSINESS_AUDIT_ROW_INVALID")
        result = _safe_code(row["result"], "BUSINESS_AUDIT_ROW_INVALID")
        if event_type not in _BUSINESS_AUDIT_EVENT_VALUES or result not in _BUSINESS_AUDIT_RESULT_VALUES:
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        operation_id = _safe_ref(
            row["operation_id"],
            "BUSINESS_AUDIT_ROW_INVALID",
        )
        if operation_id not in CONVERSATION_AUDIT_OPERATIONS:
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        details: dict[str, object] = {
            "audit_ref": _safe_ref(
                row["audit_ref"],
                "BUSINESS_AUDIT_ROW_INVALID",
                field_name="audit_ref",
            ),
            "event_type": event_type,
            "result": result,
            "operation_id": operation_id,
        }
        if row["error_code"] is not None:
            details["error_code"] = _safe_code(row["error_code"], "BUSINESS_AUDIT_ROW_INVALID")
        requested_scope = row["requested_scope_state"]
        creating = event_type in {
            BusinessAuditEventType.CONVERSATION_CREATED.value, BusinessAuditEventType.CONVERSATION_CREATE_DENIED.value,
        }
        if creating != (requested_scope is not None):
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        if requested_scope is not None:
            projected_scope = _safe_code(
                requested_scope,
                "BUSINESS_AUDIT_ROW_INVALID",
            )
            if projected_scope not in _REQUESTED_SCOPE_COMPARISON_VALUES:
                raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
            details["requested_scope_state"] = projected_scope
        http_status = row["http_status"]
        if http_status is not None:
            if type(http_status) is not int or not 400 <= http_status <= 599:
                raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
            details["http_status"] = http_status
        occurred_at = _postgres_timestamp(row["created_at"])
        if not request.since <= occurred_at <= request.until:
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        events.append(
            {
                "source": source,
                "occurred_at": evidence_utc_text(occurred_at),
                "service": "backend",
                "kind": f"business.{event_type}",
                "trace_id": trace_id,
                "details": details,
            }
        )
    detail_status = _retention_aware_status(
        request=request,
        coverage_since=coverage_since,
        scanned=scanned,
        matched=len(selected),
        retention_code="BUSINESS_AUDIT_RETENTION_GAP",
        source_truncated=clipped,
        truncated_code="BUSINESS_AUDIT_DETAIL_TRUNCATED",
    )
    window_status = _retention_aware_status(
        request=request,
        coverage_since=coverage_since,
        scanned=scanned,
        matched=total,
        retention_code="BUSINESS_AUDIT_RETENTION_GAP",
    )
    return EvidenceSourceResult(
        name=source,
        status=detail_status,
        events=tuple(events),
        aggregate={"count": total, "by_kind": by_kind, "current_task_queue": dict(queue[0])},
        detail_truncated=clipped,
        window_status=window_status,
    )


def active_database_profiles(
    instance_root: Path, state: StorageGenerationStateProjection,
) -> tuple[PostgresProfile, PostgresProfile]:
    """只从登记应用配置读取独立只读角色，并与当前活动数据库身份逐项核对。"""
    if state.phase is not StoragePhase.ACTIVE or state.active is None:
        raise EvidenceSourceError("ACTIVE_STORAGE_UNAVAILABLE")
    # 驱动只属于数据库证据读取；普通宿主控制面仍可由纯标准库解释器启动。
    try:
        from app.infrastructure.postgres import load_postgres_profile
    except ModuleNotFoundError as error:
        if error.name not in {"psycopg", "psycopg_pool"}:
            raise
        raise EvidenceSourceError("POSTGRES_DRIVER_UNAVAILABLE") from None
    binding = load_application_postgres_binding(application_postgres_binding_path(instance_root))
    active = state.active
    if (binding.instance_id, binding.database_id, binding.storage_generation) != (
        active.instance_ref, active.database_id, active.generation_ref,
    ):
        raise EvidenceSourceError("POSTGRES_IDENTITY_DRIFT")
    profiles: list[PostgresProfile] = []
    for key, domain in (("identity_reader", "wb_identity"), ("core_reader", "app_core")):
        profile = load_postgres_profile(binding.profiles[key])
        if (profile.instance_id, profile.database_id, profile.storage_generation, profile.purpose, profile.domain) != (
            binding.instance_id, binding.database_id, binding.storage_generation, "read_only", domain,
        ):
            raise EvidenceSourceError("POSTGRES_READER_BINDING_INVALID")
        profiles.append(profile)
    return profiles[0], profiles[1]


def _registration_projection(value: Mapping[str, object]) -> Mapping[str, object]:
    """只公开活动登记中的 plan、run 状态和闭合结论。

    参数:
        value（Mapping[str, object]）表示控制面活动登记检查结果。

    返回:
        Mapping[str, object]: 仅含一致性布尔值、可选 plan、run 状态和稳定码的闭合投影。

    异常:
        ValueError: 必需布尔值或任一可选引用不符合安全形态时抛出。
    """

    compliant = value.get("compliant")
    plan_id = value.get("active_plan_id")
    run_status = value.get("run_status")
    code = value.get("code")
    if type(compliant) is not bool:
        raise ValueError
    if plan_id is not None and not is_evidence_safe_reference(plan_id):
        raise ValueError
    if run_status is not None and not is_evidence_safe_reference(
        run_status,
        maximum=128,
    ):
        raise ValueError
    if code is not None and not is_evidence_safe_reference(code, maximum=128):
        raise ValueError
    return {
        "compliant": compliant,
        "plan_id": plan_id,
        "run_status": run_status,
        "code": code,
    }


def _storage_projection(value: StorageGenerationStateProjection | None) -> Mapping[str, object] | None:
    """公开 revision、阶段和各域的已登记版本与摘要，不公开代次或物理实例引用。

    参数:
        value（StorageGenerationStateProjection | None）表示可选的当前存储世代状态。

    返回:
        Mapping[str, object] | None: 有状态时返回 revision、阶段和活动 Schema；未取得状态时返回
        ``None``。
    """

    if value is None:
        return None
    return {
        "revision": value.revision,
        "phase": value.phase.value,
        "schemas": ({domain: dict(evidence) for domain, evidence in value.active.schemas.items()}
                    if value.active is not None else None),
    }


def _retention_expiry_window(request: EvidenceRequest, *, retention_seconds: int) -> tuple[int, int]:
    """PG 的 UTC 整数微秒直接使用保留索引；不依赖时区文本排序或浮点转换。"""
    from app.infrastructure.postgres import utc_microseconds

    if type(retention_seconds) is not int or retention_seconds != AUDIT_RETENTION_SECONDS:
        raise ValueError("PostgreSQL evidence 保留秒数必须精确等于固定七天")
    retention = timedelta(seconds=retention_seconds)
    return utc_microseconds(request.since + retention), utc_microseconds(request.until + retention)


def _postgres_timestamp(value: object) -> datetime:
    from app.infrastructure.postgres import datetime_from_microseconds

    if type(value) is not int:
        raise EvidenceSourceError("POSTGRES_AUDIT_TIMESTAMP_INVALID")
    try:
        return datetime_from_microseconds(value)
    except (OverflowError, ValueError) as error:
        raise EvidenceSourceError("POSTGRES_AUDIT_TIMESTAMP_INVALID") from error


def _audit_candidate_count(
    rows: Sequence[Mapping[str, object]],
    *,
    code: str,
) -> int:
    """读取同一快照中由保留索引实际圈定的候选行数。

    参数:
        rows（Sequence[Mapping[str, object]]）表示固定 ``COUNT(*) AS candidate_count`` 查询的单行结果。
        code（str）表示当前审计来源的稳定坏行分类码。

    返回:
        int: 已通过非负 64 位边界校验的候选行数，可诚实写入来源 ``scanned``。

    异常:
        EvidenceSourceError: 查询结果不是精确单行或计数越界时抛出。
    """

    if len(rows) != 1:
        raise EvidenceSourceError(code)
    return _safe_count(rows[0]["candidate_count"], code)


def _account_aggregate(
    rows: Sequence[Mapping[str, object]],
    *,
    deadline: float | None,
) -> tuple[int, dict[str, int]]:
    """校验认证聚合行并返回完整窗口计数。

    参数:
        rows（Sequence[Mapping[str, object]]）表示按事件类型和认证结果分组的 PostgreSQL 聚合行。
        deadline（float | None）表示逐行投影共用的可选绝对截止点。

    返回:
        tuple[int, dict[str, int]]: 返回窗口总数及 ``event_type:result_code`` 分类计数。

    异常:
        EvidenceSourceError: 聚合键、计数或 deadline 不符合合同时抛出。
    """

    by_kind: dict[str, int] = {}
    total = 0
    for row in rows:
        _check_deadline(deadline)
        event_type = _safe_code(row["event_type"], "ACCOUNT_AUDIT_ROW_INVALID")
        if event_type not in _ACCOUNT_AUDIT_EVENT_VALUES:
            raise EvidenceSourceError("ACCOUNT_AUDIT_ROW_INVALID")
        count = _safe_count(row["event_count"], "ACCOUNT_AUDIT_ROW_INVALID")
        by_kind[event_type] = count
        total += count
    return total, by_kind


def _conversation_aggregate(
    rows: Sequence[Mapping[str, object]],
    *,
    deadline: float | None,
) -> tuple[int, dict[str, int]]:
    """校验业务审计聚合行并返回完整窗口计数。

    参数:
        rows（Sequence[Mapping[str, object]]）表示按事件、结果和错误码分组的业务审计聚合行。
        deadline（float | None）表示逐行投影共用的可选绝对截止点。

    返回:
        tuple[int, dict[str, int]]: 返回窗口总数及 ``event_type:result:error_code`` 分类计数。

    异常:
        EvidenceSourceError: 聚合键、计数或 deadline 不符合合同时抛出。
    """

    by_kind: dict[str, int] = {}
    total = 0
    for row in rows:
        _check_deadline(deadline)
        event_type = _safe_code(row["event_type"], "BUSINESS_AUDIT_ROW_INVALID")
        result = _safe_code(row["result"], "BUSINESS_AUDIT_ROW_INVALID")
        if event_type not in _BUSINESS_AUDIT_EVENT_VALUES or result not in _BUSINESS_AUDIT_RESULT_VALUES:
            raise EvidenceSourceError("BUSINESS_AUDIT_ROW_INVALID")
        error_code = _safe_code(row["error_code"], "BUSINESS_AUDIT_ROW_INVALID")
        count = _safe_count(row["event_count"], "BUSINESS_AUDIT_ROW_INVALID")
        by_kind[f"{event_type}:{result}:{error_code}"] = count
        total += count
    return total, by_kind


def _query_postgres_batch(
    profile: PostgresProfile, statements: Sequence[tuple[str, tuple[object, ...]]], *, deadline: float | None,
) -> list[list[Mapping[str, object]]]:
    """专属只读角色在一个 RR 快照内完成计数、聚合与明细。

    启动、Schema 校验与查询共用两秒预算，并受来源采集剩余时间限制；finally 中等待连接池完成关闭，
    关闭可能延长总调用耗时。
    """
    from app.infrastructure.postgres import PostgresDatabase, PostgresError

    _check_deadline(deadline)
    if not statements or profile.purpose != "read_only" or profile.domain not in {"wb_identity", "app_core"}:
        raise EvidenceSourceError("POSTGRES_READER_BINDING_INVALID")
    query_deadline = min(time.monotonic() + _POSTGRES_QUERY_SECONDS, deadline or float("inf"))

    async def query() -> list[list[Mapping[str, object]]]:
        database = PostgresDatabase(profile)
        try:
            async with asyncio.timeout_at(query_deadline):
                await database.astart()
                if profile.domain == "wb_identity":
                    from agent_contracts.release_identity import IDENTITY_SCHEMA_VERSION
                    from business_workbench.accounts import SCHEMA_FINGERPRINT
                    version, fingerprint = IDENTITY_SCHEMA_VERSION, SCHEMA_FINGERPRINT
                else:
                    from app.infrastructure.app_schema import (
                        POSTGRES_SCHEMA_FINGERPRINT,
                        POSTGRES_SCHEMA_VERSION,
                    )
                    version, fingerprint = POSTGRES_SCHEMA_VERSION, POSTGRES_SCHEMA_FINGERPRINT
                await database.validate_schema(domain=profile.domain, version=version, fingerprint=fingerprint)
                async with database.transaction(deadline=query_deadline, read_only=True) as connection:
                    return [list(await connection.fetch_all(sql, parameters)) for sql, parameters in statements]
        finally:
            await database.aclose()

    try:
        rows = asyncio.run(query())
    except (TimeoutError, PostgresError) as error:
        code = "EVIDENCE_DEADLINE_EXCEEDED" if time.monotonic() >= query_deadline else "POSTGRES_QUERY_UNAVAILABLE"
        raise EvidenceSourceError(code) from error
    _check_deadline(deadline)
    return rows


def _validate_stdout_event(event: Mapping[str, object], role: str) -> datetime | None:
    """核验参与窗口计数和 Trace 查询的字段，返回事件自带的 UTC 时间。"""
    for field_name in ("event_name", "operation_id", "trace_id"):
        reference = event.get(field_name)
        if reference is not None and not is_evidence_safe_reference(reference):
            raise EvidenceSourceError("STDOUT_EVENT_INVALID")
    for field_name in ("level", "logger", "status", "timestamp"):
        value = event.get(field_name)
        if value is not None and not isinstance(value, str):
            raise EvidenceSourceError("STDOUT_EVENT_INVALID")
    if (role == "gateway" and event.get("event_name") == HTTP_EDGE_REQUEST_COMPLETED_EVENT
            and _stdout_metadata_value(event, "direction") != HttpDirection.EDGE.value):
        raise EvidenceSourceError("STDOUT_EVENT_INVALID")
    timestamp = event.get("timestamp")
    return _normalized_timestamp(timestamp) if timestamp is not None else None


def _stdout_metadata_value(value: Mapping[str, object], field_name: str) -> object:
    """读取 v3 顶层或嵌套 context 中的一个固定元数据字段，不复制 context。"""

    if field_name in value:
        return value[field_name]
    context = value.get("context")
    if isinstance(context, Mapping):
        return context.get(field_name)
    return None


def _canonical_directory(path: Path) -> Path:
    """验证并返回规范、无链接目录。

    参数:
        path（Path）表示待枚举的绝对候选目录。

    返回:
        Path: 与严格解析结果一致且父链无重定向的目录原路径。

    异常:
        EvidenceSourceError: 路径非绝对、不存在、不是目录或任一组件可重定向时抛出。
    """

    try:
        if not path.is_absolute() or path.is_symlink() or has_redirect_path_component(path):
            raise OSError
        resolved = path.resolve(strict=True)
        metadata = path.stat(follow_symlinks=False)
        if resolved != path or not stat.S_ISDIR(metadata.st_mode):
            raise OSError
        return path
    except (OSError, ValueError) as exc:
        raise EvidenceSourceError("EVIDENCE_DIRECTORY_UNSAFE") from exc


def _safe_ref(
    value: object,
    code: str,
    *,
    field_name: str | None = None,
    exact_pattern: re.Pattern[str] | None = None,
) -> str:
    """要求数据库、release 或 stdout 引用满足字段身份和中央凭据拒绝规则。

    参数:
        value（object）表示来自持久化记录的未信任引用值。
        code（str）表示校验失败时归属当前记录类型的稳定来源码。
        field_name（str | None）表示可选中央结构化引用字段名。
        exact_pattern（re.Pattern[str] | None）表示来源自有随机引用的完整形态。

    返回:
        str: 已验证可进入机器证据的安全引用文本。

    异常:
        EvidenceSourceError: 值不是 SafeRef 时抛出调用方提供的稳定码。
    """

    if field_name == "trace_id":
        valid = is_safe_trace_reference(value)
    elif field_name is not None:
        valid = is_structured_log_reference(field_name, value)
    else:
        valid = is_evidence_safe_reference(value)
    if exact_pattern is not None:
        valid = valid and isinstance(value, str) and exact_pattern.fullmatch(value) is not None
    valid = valid and is_evidence_safe_reference(value)
    if not valid:
        raise EvidenceSourceError(code)
    assert isinstance(value, str)
    return value


def _safe_code(value: object, code: str) -> str:
    """要求枚举和稳定状态码满足较短 SafeRef。

    参数:
        value（object）表示来自审计记录的枚举、事件或状态码。
        code（str）表示校验失败时归属当前记录类型的稳定来源码。

    返回:
        str: 长度和字符集均闭合的短代码。

    异常:
        EvidenceSourceError: 值不是字符串或不符合短代码形态时抛出。
    """

    if (
        not isinstance(value, str)
        or _SAFE_CODE_PATTERN.fullmatch(value) is None
        or not is_evidence_safe_reference(value, maximum=128)
    ):
        raise EvidenceSourceError(code)
    return value


def _safe_count(value: object, code: str) -> int:
    """要求聚合或业务计数是有界非负整数。

    参数:
        value（object）表示 PostgreSQL 记录或 stdout 聚合中的未信任计数。
        code（str）表示校验失败时归属当前记录类型的稳定来源码。

    返回:
        int: 不超过有符号 64 位上限的非负计数。

    异常:
        EvidenceSourceError: 布尔值、负数、超界数或非整数输入时抛出。
    """

    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise EvidenceSourceError(code)
    return value


def _check_deadline(deadline: float | None) -> None:
    """在来源读取边界检查统一证据采集截止点。

    参数:
        deadline（float | None）表示单调时钟绝对截止点；``None`` 用于不受全局编排的聚焦调用。

    异常:
        EvidenceSourceError: 当前单调时钟已达到或超过截止点时抛出。
    """

    if deadline is not None and time.monotonic() >= deadline:
        raise EvidenceSourceError("EVIDENCE_DEADLINE_EXCEEDED")


def _normalized_timestamp(value: object) -> datetime:
    """解析有时区时间并统一为 UTC。

    参数:
        value（object）表示 PostgreSQL 或 Docker 文档中的未信任时间文本。

    返回:
        datetime: 保持原瞬时且统一到 UTC 的有时区时间；纳秒输入截到微秒精度。

    异常:
        EvidenceSourceError: 值不是有界字符串、日历无效或缺少可计算时区时抛出。
    """

    try:
        return normalize_evidence_rfc3339_timestamp(value)
    except ValueError as exc:
        raise EvidenceSourceError("EVIDENCE_TIMESTAMP_INVALID") from exc


__all__ = [
    "ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME",
    "CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME",
    "EvidenceSourceError",
    "EvidenceSourceResult",
    "RELEASE_EVIDENCE_SOURCE_NAME",
    "POSTGRES_EVIDENCE_SOURCE_NAMES",
    "active_database_profiles",
    "collect_account_postgres_source",
    "collect_conversation_postgres_source",
    "collect_release_identity_source",
    "collect_stdout_source",
    "unavailable_source",
]
