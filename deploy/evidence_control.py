"""统一编排活动发布、Docker stdout 与双 PostgreSQL 的只读证据查询。"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol
from uuid import uuid4

from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES
from agent_contracts.deployment.storage.generation import StorageGenerationStateProjection
from deploy.control_plane.contracts import CommandRunner
from deploy.evidence_contracts import (
    EVIDENCE_EMISSION_GUARANTEE,
    EVIDENCE_QUERY_SCHEMA,
    EVIDENCE_SUMMARY_SCHEMA,
    MAX_EVIDENCE_DETAIL_BYTES,
    ActiveEvidenceRuntimeConfig,
    EvidenceRequest,
    evidence_utc_text,
    normalize_evidence_rfc3339_timestamp,
)
from deploy.evidence_sources import (
    ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME,
    CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME,
    POSTGRES_EVIDENCE_SOURCE_NAMES,
    RELEASE_EVIDENCE_SOURCE_NAME,
    EvidenceSourceError,
    EvidenceSourceResult,
    active_database_profiles,
    collect_account_postgres_source,
    collect_conversation_postgres_source,
    collect_release_identity_source,
    collect_stdout_source,
    unavailable_source,
)
from deploy.json_contract import newest_json_items_within

_SOURCE_COLLECTION_LIMIT: Final[int] = 5_000
EVIDENCE_COLLECTION_TIMEOUT_SECONDS: Final[float] = 5.0


class EvidenceContext(Protocol):
    """证据编排所需的最小运维上下文。"""

    @property
    def instance_root(self) -> Path:
        """返回登记实例根。"""

        ...

    @property
    def active_release(self) -> Path | None:
        """返回可选活动 release。"""

        ...


LogCollector = Callable[..., Iterable[Mapping[str, object]]]
StorageStateReader = Callable[[Path], StorageGenerationStateProjection]


def collect_evidence_document(
    context: EvidenceContext,
    *,
    runner: CommandRunner,
    request: EvidenceRequest,
    registration: Mapping[str, object],
    runtime_config: ActiveEvidenceRuntimeConfig,
    collect_logs: LogCollector,
    read_storage_state: StorageStateReader,
    include_events: bool,
    absolute_deadline: float | None = None,
    release_segments: Mapping[str, list[dict[str, object]]] | None = None,
) -> Mapping[str, object]:
    """以共享五秒采集期限读取登记来源，并以 ``partial`` 明示缺口。

    参数:
        context（EvidenceContext）表示活动 release 与实例根的只读运维上下文。
        runner（CommandRunner）表示执行受治理 Docker 日志命令的控制面运行器。
        request（EvidenceRequest）表示已经闭合的时间窗口、trace 与结果上限。
        registration（Mapping[str, object]）表示活动发布登记的安全状态投影。
        runtime_config（ActiveEvidenceRuntimeConfig）表示从活动 resolved env 单次形成的 PostgreSQL
            审计保留期投影。
        collect_logs（LogCollector）表示复用现有日志治理入口的注入式收集器。
        read_storage_state（StorageStateReader）表示读取活动应用存储绑定和 revision 的状态函数。
        include_events（bool）表示是否输出 trace 事件明细；为假时只输出窗口汇总。
        absolute_deadline（float | None）表示运维入口在读取活动登记与 resolved env 前冻结的可选
            单调时钟截止点；省略时由本函数建立完整五秒预算。

    返回:
        Mapping[str, object]: 带唯一采集身份、来源状态、窗口聚合及可选事件的机器文档。

    安全:
        所有来源共享同一采集截止点；PostgreSQL 连接池关闭仍等待完成，总调用耗时可能超过采集期限。
        来源异常仅形成稳定状态码，不把异常原文或未投影记录写入结果。
    """

    collected_at = datetime.now(UTC)
    started_at = time.monotonic()
    if absolute_deadline is not None and (
        isinstance(absolute_deadline, bool)
        or not isinstance(absolute_deadline, int | float)
        or not math.isfinite(absolute_deadline)
    ):
        raise TypeError("absolute_deadline 必须是单调时钟数值或 None")
    deadline = started_at + EVIDENCE_COLLECTION_TIMEOUT_SECONDS
    if absolute_deadline is not None:
        deadline = min(deadline, float(absolute_deadline))
    if deadline <= started_at:
        raise EvidenceSourceError("EVIDENCE_DEADLINE_EXCEEDED")
    limit_commands = getattr(runner, "limit_command_timeout", None)
    command_budget = limit_commands(lambda: _remaining_budget(deadline)) if callable(limit_commands) else nullcontext()
    with command_budget:
        return _collect_evidence_with_deadline(
            context,
            runner=runner,
            request=request,
            registration=registration,
            runtime_config=runtime_config,
            collect_logs=collect_logs,
            read_storage_state=read_storage_state,
            include_events=include_events,
            release_segments=release_segments,
            deadline=deadline,
            collected_at=collected_at,
        )


def _collect_evidence_with_deadline(
    context: EvidenceContext,
    *,
    runner: CommandRunner,
    request: EvidenceRequest,
    registration: Mapping[str, object],
    runtime_config: ActiveEvidenceRuntimeConfig,
    collect_logs: LogCollector,
    read_storage_state: StorageStateReader,
    include_events: bool,
    release_segments: Mapping[str, list[dict[str, object]]] | None,
    deadline: float,
    collected_at: datetime,
) -> Mapping[str, object]:
    """在同一采集时间截面汇总来源，超期或失败来源保留独立状态码。

    ``deadline`` 使用单调时钟，``collected_at`` 是所有来源共享的 UTC 留存判断截面；
    其余输入与 ``collect_evidence_document`` 相同。双 PostgreSQL 读取前后若存储 revision
    漂移，会整源降级，避免拼接不同活动绑定的证据。结果按 ``include_events`` 返回详细查询或汇总。
    """

    results: dict[str, EvidenceSourceResult] = {}

    state_before: StorageGenerationStateProjection | None = None
    storage_code: str | None = None
    try:
        state_before = read_storage_state(context.instance_root)
    except (OSError, TypeError, ValueError):
        storage_code = "STORAGE_STATE_UNAVAILABLE"

    release_result, release = _collect_safely(
        RELEASE_EVIDENCE_SOURCE_NAME,
        lambda: collect_release_identity_source(
            active_release=context.active_release,
            registration=registration,
            storage_state=state_before,
            deadline=deadline,
        ),
    )
    results[release_result.name] = release_result

    for index, role in enumerate(DEPLOYMENT_SERVICE_ROLES):
        name = f"stdout.{role}"
        # 未使用的预算顺延给后续来源，容器读取为数据库取证保留时间。
        now = time.monotonic()
        source_deadline = now + (deadline - now) / (len(DEPLOYMENT_SERVICE_ROLES) - index + 1)
        try:
            remaining = _remaining_budget(source_deadline)
            documents = collect_logs(
                context,
                runner=runner,
                roles=(role,),
                tail=_SOURCE_COLLECTION_LIMIT,
                since=request.docker_since,
                # 单次流式读取完整窗口，再由来源适配器同时形成全窗口聚合与 trace 明细。
                trace_id=None,
                until=request.until_text,
                timeout_seconds=remaining,
                absolute_deadline=source_deadline,
            )
            try:
                results[name] = collect_stdout_source(
                    role=role,
                    documents=documents,
                    request=request,
                    collection_limit=_SOURCE_COLLECTION_LIMIT,
                    detail_maximum_bytes=MAX_EVIDENCE_DETAIL_BYTES,
                    release_segments=release_segments[role] if release_segments is not None else None,
                    deadline=source_deadline,
                )
            finally:
                close_documents = getattr(documents, "close", None)
                if callable(close_documents):
                    close_documents()
        except EvidenceSourceError as exc:
            results[name] = unavailable_source(name, exc.code)
        except Exception:
            results[name] = unavailable_source(
                name,
                "EVIDENCE_DEADLINE_EXCEEDED" if time.monotonic() >= source_deadline else "STDOUT_SOURCE_UNAVAILABLE",
            )

    database_results = _collect_database_sources(
        context.instance_root,
        request=request,
        state=state_before,
        unavailable_code=storage_code,
        deadline=deadline,
        coverage_since=(
            collected_at - timedelta(seconds=runtime_config.audit_retention_seconds)
            if runtime_config.audit_retention_seconds is not None
            else None
        ),
        retention_seconds=runtime_config.audit_retention_seconds,
    )
    results.update(database_results)
    if state_before is not None and storage_code is None and time.monotonic() < deadline:
        try:
            state_after = read_storage_state(context.instance_root)
        except (OSError, TypeError, ValueError):
            state_after = None
        if state_after != state_before:
            for name in POSTGRES_EVIDENCE_SOURCE_NAMES:
                results[name] = unavailable_source(name, "STORAGE_REVISION_DRIFT")
    elif time.monotonic() >= deadline:
        for name in POSTGRES_EVIDENCE_SOURCE_NAMES:
            results[name] = unavailable_source(name, "EVIDENCE_DEADLINE_EXCEEDED")

    expected_names = _expected_source_names()
    if set(results) != set(expected_names) or len(results) != len(expected_names):
        raise RuntimeError("统一 evidence 来源集合未精确覆盖中央服务职责")
    ordered_results = [results[name] for name in expected_names]
    indexed_events = list(enumerate(event for result in ordered_results for event in result.events))
    indexed_events.sort(
        key=lambda item: (
            normalize_evidence_rfc3339_timestamp(item[1].get("occurred_at")),
            str(item[1].get("source", "")),
            str(item[1].get("kind", "")),
            item[0],
        )
    )
    all_events = [event for _stable_order, event in indexed_events]
    number_bounded_events = all_events[-request.limit :] if include_events else []
    published_events = (
        newest_json_items_within(
            number_bounded_events,
            maximum_bytes=MAX_EVIDENCE_DETAIL_BYTES,
        )
        if include_events
        else []
    )
    clipped = include_events and len(published_events) < len(all_events)
    detail_truncated = include_events and (clipped or any(result.detail_truncated for result in ordered_results))
    window_completeness = _completeness_document(
        ordered_results,
        truncated=False,
        use_window_status=True,
    )
    completeness = _completeness_document(
        ordered_results,
        truncated=detail_truncated,
    )
    source_documents = {result.name: dict(result.status) for result in ordered_results}
    window_source_documents = {result.name: dict(result.window_status or result.status) for result in ordered_results}
    aggregates = {result.name: dict(result.aggregate or {"count": 0, "by_kind": {}}) for result in ordered_results}
    query: dict[str, object] = {
        "since": request.since_text,
        "until": request.until_text,
    }
    if include_events:
        query["limit"] = request.limit
    if include_events and request.trace_id is not None:
        query["trace_id"] = request.trace_id
    document: dict[str, object] = {
        "schema": EVIDENCE_QUERY_SCHEMA if include_events else EVIDENCE_SUMMARY_SCHEMA,
        "collection_id": f"evc_{uuid4().hex}",
        "generated_at": evidence_utc_text(collected_at),
        "release": release,
        "query": query,
        "aggregate_scope": "window",
        "completeness": completeness,
        "sources": source_documents if include_events else window_source_documents,
        "aggregates": aggregates,
    }
    if include_events:
        document["window_completeness"] = window_completeness
        document["window_sources"] = window_source_documents
        document["events"] = published_events
    return document


def project_evidence_summary(
    snapshot: Mapping[str, object],
) -> Mapping[str, object]:
    """从同一次详细证据采集派生无逐行事件的 summary 投影。

    派生文档保留 ``collection_id``、生成时间和来源状态，但只保留窗口范围；聚合与窗口完整性均来自
    同轮未按 trace 过滤的来源读取。

    参数:
        snapshot（Mapping[str, object]）表示带 ``window_sources`` 的详细证据采集结果。

    返回:
        Mapping[str, object]: 与详细文档共享采集身份、但移除 trace 条件和事件数组的窗口汇总。

    异常:
        ValueError: snapshot 不是查询合同、缺少采集身份或窗口来源投影时抛出。
    """

    query = snapshot.get("query")
    collection_id = snapshot.get("collection_id")
    generated_at = snapshot.get("generated_at")
    release = snapshot.get("release")
    window_sources = snapshot.get("window_sources")
    window_completeness = snapshot.get("window_completeness")
    aggregates = snapshot.get("aggregates")
    if (
        snapshot.get("schema") != EVIDENCE_QUERY_SCHEMA
        or not isinstance(query, Mapping)
        or not isinstance(collection_id, str)
        or not isinstance(generated_at, str)
        or (release is not None and not isinstance(release, Mapping))
        or not isinstance(window_sources, Mapping)
        or not isinstance(window_completeness, Mapping)
        or not isinstance(aggregates, Mapping)
    ):
        raise ValueError("详细证据 snapshot 不符合 summary 派生合同")
    since_text = query.get("since")
    until_text = query.get("until")
    try:
        generated_at_value = normalize_evidence_rfc3339_timestamp(generated_at)
        since_value = normalize_evidence_rfc3339_timestamp(since_text)
        until_value = normalize_evidence_rfc3339_timestamp(until_text)
    except ValueError as exc:
        raise ValueError("详细证据 snapshot 不符合 summary 派生合同") from exc
    if since_value > until_value or generated_at_value < until_value:
        raise ValueError("详细证据 snapshot 不符合 summary 派生合同")
    return {
        "schema": EVIDENCE_SUMMARY_SCHEMA,
        "collection_id": collection_id,
        "generated_at": generated_at,
        "release": release,
        "query": {"since": since_text, "until": until_text},
        "aggregate_scope": "window",
        "completeness": window_completeness,
        "sources": window_sources,
        "aggregates": aggregates,
    }


def _collect_database_sources(
    instance_root: Path,
    *,
    request: EvidenceRequest,
    state: StorageGenerationStateProjection | None,
    unavailable_code: str | None,
    deadline: float,
    coverage_since: datetime | None,
    retention_seconds: int | None,
) -> Mapping[str, EvidenceSourceResult]:
    """从同一活动绑定取得认证和会话职责配置，分别读取审计记录。

    参数:
        instance_root（Path）表示登记实例根，数据库职责配置只能从其活动绑定派生。
        request（EvidenceRequest）表示两个审计来源共用的窗口、trace 和明细上限。
        state（StorageGenerationStateProjection | None）表示采集开始时读取的存储世代状态。
        unavailable_code（str | None）表示状态文件读取失败时使用的稳定原因码。
        deadline（float）表示 PostgreSQL 读取和投影共用的绝对截止点。
        coverage_since（datetime | None）表示活动认证审计配置对应的精确保留起点。
        coverage_since（datetime | None）表示活动业务审计配置对应的精确保留起点。
        retention_seconds（int | None）表示与认证保留起点同源的固定秒数，用于消费既有索引。
        retention_seconds（int | None）表示与业务保留起点同源的固定秒数，用于消费既有索引。

    返回:
        Mapping[str, EvidenceSourceResult]: 始终同时包含 auth 与 conversation 的独立来源结果。

    安全:
        不接受调用方自由提供的数据库连接配置；无活动绑定或路径合同失败时两个来源均失败关闭。
    """

    if state is None:
        code = unavailable_code or "ACTIVE_STORAGE_UNAVAILABLE"
        return {
            ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME: unavailable_source(ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME, code),
            CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME: unavailable_source(
                CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME,
                code,
            ),
        }
    try:
        account_database, conversation_database = active_database_profiles(instance_root, state)
    except EvidenceSourceError as exc:
        return {
            ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME: unavailable_source(
                ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME,
                exc.code,
            ),
            CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME: unavailable_source(
                CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME,
                exc.code,
            ),
        }
    account_result = (
        unavailable_source(ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME, "ACCOUNT_AUDIT_CONFIG_UNAVAILABLE")
        if coverage_since is None or retention_seconds is None
        else _source_or_unavailable(
            ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME,
            lambda: collect_account_postgres_source(
                account_database,
                request=request,
                coverage_since=coverage_since,
                retention_seconds=retention_seconds,
                deadline=deadline,
            ),
            "ACCOUNT_AUDIT_UNAVAILABLE",
        )
    )
    conversation_result = (
        unavailable_source(
            CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME,
            "BUSINESS_AUDIT_CONFIG_UNAVAILABLE",
        )
        if coverage_since is None or retention_seconds is None
        else _source_or_unavailable(
            CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME,
            lambda: collect_conversation_postgres_source(
                conversation_database,
                request=request,
                coverage_since=coverage_since,
                retention_seconds=retention_seconds,
                deadline=deadline,
            ),
            "BUSINESS_AUDIT_UNAVAILABLE",
        )
    )
    return {
        ACCOUNT_POSTGRES_EVIDENCE_SOURCE_NAME: account_result,
        CONVERSATION_POSTGRES_EVIDENCE_SOURCE_NAME: conversation_result,
    }


def _expected_source_names() -> tuple[str, ...]:
    """从中央服务职责派生 stdout 来源并闭合统一 collector 的完整目录。

    返回:
        tuple[str, ...]: release 身份、按中央角色顺序派生的 stdout 及双 PostgreSQL 来源名称。

    异常:
        RuntimeError: release、派生 stdout 或本地持久来源出现重复职责时抛出。

    治理:
        调用方对实际结果执行 exact-set 校验；服务角色只能从 ``DEPLOYMENT_SERVICE_ROLES``
        自动进入目录，不能在 collector 另加平行列表。
    """

    names = (
        RELEASE_EVIDENCE_SOURCE_NAME,
        *(f"stdout.{role}" for role in DEPLOYMENT_SERVICE_ROLES),
        *POSTGRES_EVIDENCE_SOURCE_NAMES,
    )
    if len(names) != len(set(names)):
        raise RuntimeError("统一 evidence 来源目录存在重复职责")
    return names


def _remaining_budget(deadline: float) -> float:
    """返回共享采集期限的正剩余秒数；到期后拒绝继续采集当前来源。

    参数:
        deadline（float）表示按单调时钟记录的绝对截止点。

    返回:
        float: 当前来源仍可使用的严格正秒数。

    异常:
        EvidenceSourceError: 预算已经耗尽时以稳定 deadline 码抛出。
    """

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EvidenceSourceError("EVIDENCE_DEADLINE_EXCEEDED")
    return remaining


def _source_or_unavailable(
    name: str,
    collector: Callable[[], EvidenceSourceResult],
    fallback_code: str,
) -> EvidenceSourceResult:
    """隔离一个来源，且不把异常原文带入结果。

    参数:
        name（str）表示编排器期望的固定来源名称。
        collector（Callable[[], EvidenceSourceResult]）表示不接受参数的单来源只读收集函数。
        fallback_code（str）表示非合同异常对应的稳定不可用码。

    返回:
        EvidenceSourceResult: 名称匹配时返回收集结果，否则返回不含异常原文的不可用结果。
    """

    try:
        result = collector()
        if result.name != name:
            raise ValueError
        return result
    except EvidenceSourceError as exc:
        return unavailable_source(name, exc.code)
    except Exception:
        return unavailable_source(name, fallback_code)


def _collect_safely(
    name: str,
    collector: Callable[[], tuple[EvidenceSourceResult, Mapping[str, object] | None]],
) -> tuple[EvidenceSourceResult, Mapping[str, object] | None]:
    """隔离 release 身份的双返回值收集。

    参数:
        name（str）表示编排器要求的 release 来源名称。
        collector（Callable[[], tuple[EvidenceSourceResult, Mapping[str, object] | None]]）表示同时返回
            来源状态与安全 release 文档的只读收集函数。

    返回:
        tuple[EvidenceSourceResult, Mapping[str, object] | None]: 成功时返回来源状态及 release 文档；
        失败时返回稳定不可用状态和 ``None``。
    """

    try:
        result, document = collector()
        if result.name != name:
            raise ValueError
        return result, document
    except EvidenceSourceError as exc:
        return unavailable_source(name, exc.code), None
    except Exception:
        return unavailable_source(name, "RELEASE_IDENTITY_UNAVAILABLE"), None


def _completeness_document(
    results: Sequence[EvidenceSourceResult],
    *,
    truncated: bool,
    use_window_status: bool = False,
) -> Mapping[str, object]:
    """汇总来源状态；任何缺口都不得输出伪 complete。

    参数:
        results（Sequence[EvidenceSourceResult]）表示固定来源顺序下的全部收集结果。
        truncated（bool）表示最终跨来源事件上限是否再次裁掉了详细结果。
        use_window_status（bool）表示按同次读取保存的全窗口状态汇总；为假时按 trace 明细状态汇总。

    返回:
        Mapping[str, object]: 包含 complete/partial、best-effort 保证和去重原因码的完整性文档。
    """

    reasons: set[str] = set()
    for result in results:
        source_status = (
            result.window_status if use_window_status and result.window_status is not None else result.status
        )
        status = source_status.get("status")
        code = source_status.get("code")
        if status != "complete":
            reasons.add(str(code) if isinstance(code, str) else f"{result.name}.incomplete")
    if truncated:
        reasons.add("EVIDENCE_RESULT_TRUNCATED")
    return {
        "collection_status": "partial" if reasons else "complete",
        "emission_guarantee": EVIDENCE_EMISSION_GUARANTEE,
        "reasons": sorted(reasons),
    }


__all__ = [
    "EVIDENCE_COLLECTION_TIMEOUT_SECONDS",
    "EvidenceContext",
    "collect_evidence_document",
    "project_evidence_summary",
]
