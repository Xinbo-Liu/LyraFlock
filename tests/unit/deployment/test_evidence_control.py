"""统一证据合同、来源安全投影和 CLI 路由的定向测试。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import deploy.control_plane.local_io as cli_dependency_local_io
from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES
from agent_contracts.deployment.storage.generation import StorageGenerationStateProjection, StoragePhase
from agent_contracts.observability.audit import (
    AUDIT_RETENTION_SECONDS,
)
from agent_contracts.observability.http import DEPLOYMENT_LOG_EVENT_SCHEMA
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.observability.logger import JsonRedactingFormatter
from deploy import cli_commands, evidence_control, evidence_sources, log_streams
from deploy import deploy as deployment_cli
from deploy import operator_control as operator
from deploy.cli_contract import CliDocumentResult
from deploy.control_plane.contracts import CommandExecutionPolicy, CompletedCommand
from deploy.evidence_contracts import (
    EVIDENCE_QUERY_SCHEMA,
    EVIDENCE_SUMMARY_SCHEMA,
    ActiveEvidenceRuntimeConfig,
    EvidenceRequest,
    EvidenceRequestError,
    build_evidence_request,
)
from deploy.evidence_control import collect_evidence_document, project_evidence_summary
from deploy.evidence_sources import (
    EvidenceSourceError,
    collect_account_postgres_source,
    collect_conversation_postgres_source,
    collect_stdout_source,
)
from deploy.json_contract import canonical_json_bytes
from scripts.common.release_identity import load_release_identity

_NOW = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)
_TRACE = "trace-evidence-one"
_EXACT_RETENTION_COVERAGE = _NOW - timedelta(days=7)


@dataclass(frozen=True, slots=True)
class _EvidenceContext:
    """证据编排测试所需的最小上下文。"""

    instance_root: Path
    active_release: Path | None = None


class _UnusedRunner:
    """拒绝意外外部命令的 runner。"""

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回空的隔离环境。

        返回:
            Mapping[str, str]: 不提供任何宿主环境变量的空映射。
        """

        return {}

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """任何外部命令都表示测试越界。

        参数:
            args（Sequence[str]）表示意外尝试执行的命令参数，仅用于失败断言。
            cwd（Path | None）表示被测代码意外指定的工作目录。
            env（Mapping[str, str] | None）表示被测代码意外指定的隔离环境。
            check（bool）表示被测代码意外指定的退出码策略。
            execution_policy（CommandExecutionPolicy | None）表示被测代码意外指定的执行策略。

        返回:
            CompletedCommand: 本替身永不返回完成结果。

        异常:
            AssertionError: 任何调用都会抛出，并安全显示合成命令参数。
        """

        del cwd, env, check, execution_policy
        raise AssertionError(tuple(args))


def _request(*, trace_id: str | None = _TRACE, limit: int = 20) -> EvidenceRequest:
    """构造冻结一小时窗口的证据请求。

    参数:
        trace_id（str | None）表示测试明细锚点；为空时构造汇总请求。
        limit（int）表示测试场景允许返回的最多事件数。

    返回:
        EvidenceRequest: 终点固定为 ``_NOW``、跨度一小时的已验证请求。
    """

    return build_evidence_request(
        trace_id=trace_id,
        since="1h",
        until=None,
        limit=limit,
        require_trace=trace_id is not None,
        now=_NOW,
    )


def _seed_accounts(database: PostgresDatabase, events: tuple[tuple[int, str, str], ...]) -> None:
    """以真实本地账号产生审计外键，精确构造可复现的微秒时间边界。"""
    import secrets

    from business_workbench.accounts import AccountStore

    async def write() -> None:
        pool = PostgresDatabase(database.profile)
        await pool.astart()
        try:
            account = await AccountStore(pool).initialize(
                "audit-admin", secrets.token_urlsafe(32),
                organization_context_ref="org_test", department_ref="dept_test",
            )
            async with pool.transaction() as connection:
                for revision, (ref, trace, timestamp) in enumerate(events, start=2):
                    await connection.execute(
                        "INSERT INTO wb_identity.account_audit VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                        (f"{ref:032d}", utc_microseconds(datetime.fromisoformat(timestamp)),
                         trace, "secret-subject-digest", account.account_ref,
                         "identity_changed", revision - 1, revision),
                    )
        finally:
            await pool.aclose()

    asyncio.run(write())


def _seed_audit(
    database: PostgresDatabase, table: str, columns: tuple[str, ...], rows: list[tuple[object, ...]]
) -> None:
    """用正式 Schema 写入合成审计；时间表示在写入边界转 UTC 微秒。"""

    async def write() -> None:
        pool = PostgresDatabase(database.profile)
        await pool.astart()
        try:
            async with pool.transaction() as connection:
                for row in rows:
                    record = dict(zip(columns, row, strict=True))
                    if table == "app_core.business_audit_events":
                        record.setdefault("identity_source", "workbench")
                        for name in (
                            "authorization_space_ref",
                            "identity_partition_ref",
                            "credential_ref",
                            "auth_session_ref",
                            "principal_id",
                            "org_context_ref",
                            "department_id",
                            "permission_epoch",
                            "object_ref",
                        ):
                            record.setdefault(name, "sensitive-test-fixture")
                    for name in ("created_at", "retention_expires_at"):
                        record[name] = utc_microseconds(datetime.fromisoformat(str(record[name])))
                    query = (
                        "INSERT INTO "
                        + table
                        + " ("
                        + ",".join(record)
                        + ") VALUES ("
                        + ",".join("%s" for _ in record)
                        + ")"
                    )
                    await connection.execute(query, tuple(record.values()))
        finally:
            await pool.aclose()

    asyncio.run(write())


def _audit_snapshot(database: PostgresDatabase) -> list[dict[str, object]]:
    """独立只读角色核对完整前后记录，查询器不能改变审计或跨域写入。"""
    table = "wb_identity.account_audit" if database.profile.domain == "wb_identity" else (
        "app_core.business_audit_events"
    )

    async def read() -> list[dict[str, object]]:
        pool = PostgresDatabase(database.profile)
        await pool.astart()
        try:
            async with pool.transaction(read_only=True) as connection:
                return [
                    dict(row) for row in await connection.fetch_all("SELECT * FROM " + table + " ORDER BY audit_ref")
                ]
        finally:
            await pool.aclose()

    return asyncio.run(read())


def test_evidence_path_control_characters_keep_stable_unsafe_codes(tmp_path: Path) -> None:
    """目录规范化拒绝控制字符时，证据来源仍返回稳定 unsafe 分类。"""

    unsafe_path = tmp_path / "unsafe\npath"
    with pytest.raises(EvidenceSourceError, match="^EVIDENCE_DIRECTORY_UNSAFE$") as directory_error:
        evidence_sources._canonical_directory(unsafe_path)
    assert directory_error.value.code == "EVIDENCE_DIRECTORY_UNSAFE"


def _runtime_config() -> ActiveEvidenceRuntimeConfig:
    """构造双职责 PostgreSQL 固定七天审计保留期的活动 evidence 配置。"""

    return ActiveEvidenceRuntimeConfig(
        audit_retention_seconds=AUDIT_RETENTION_SECONDS,
    )


def _model_stdout_document(
    role: str,
    *,
    trace_id: str = _TRACE,
    model_role: str = "conversation_chat",
) -> Mapping[str, object]:
    """构造一条经过 deployment 日志 Schema 包装的模型终态。

    参数:
        role（str）表示日志文档所属的登记服务角色。
        trace_id（str）表示用于区分目标 trace 与窗口其他调用的安全关联值。
        model_role（str）表示中央登记的模型调用职责。

    返回:
        Mapping[str, object]: attempt_count 为一且通过中央生命周期合同的模型成功终态。
    """

    return {
        "schema": DEPLOYMENT_LOG_EVENT_SCHEMA,
        "service": role,
        "docker_timestamp": "2026-08-11T11:30:00.000000000Z",
        "event": {
            "level": "info",
            "logger": "app.observability.diagnostic",
            "event_name": "model.generation.completed",
            "trace_id": trace_id,
            "operation_id": "span-model-generation",
            "status": "success",
            "context": {
                "span_id": "span-model-generation",
                "operation_kind": "model.generation",
                "model_role": model_role,
                "attempt_count": 1,
                "duration_ms": 125,
            },
        },
        "truncated": False,
    }


def _accepted_stdout_document(role: str) -> Mapping[str, object]:
    """构造一条 HTTP 202 已受理终态。

    参数:
        role（str）表示日志文档所属的登记服务角色。

    返回:
        Mapping[str, object]: 带 edge direction 和 202 状态的 deployment 日志文档。
    """

    return {
        "schema": DEPLOYMENT_LOG_EVENT_SCHEMA,
        "service": role,
        "docker_timestamp": "2026-08-11T11:30:00.000000000Z",
        "event": {
            "level": "info",
            "logger": "caddy.access",
            "event_name": "http.edge.request.completed",
            "trace_id": _TRACE,
            "direction": "edge",
            "http_method": "POST",
            "route_class": "business",
            "status": "completed",
            "http_status": 202,
            "duration_ms": 125,
            "request_bytes": 10,
            "response_bytes": 20,
        },
        "truncated": False,
    }


def test_evidence_request_requires_trace_and_closes_limit_and_seven_day_window() -> None:
    """详细查询不得退化为任意时间或无限量事件扫描。"""

    with pytest.raises(EvidenceRequestError, match="EVIDENCE_TRACE_REQUIRED"):
        build_evidence_request(
            trace_id=None,
            since="1h",
            until=None,
            limit=20,
            require_trace=True,
            now=_NOW,
        )
    with pytest.raises(EvidenceRequestError, match="EVIDENCE_LIMIT_INVALID"):
        build_evidence_request(
            trace_id=_TRACE,
            since="1h",
            until=None,
            limit=1001,
            require_trace=True,
            now=_NOW,
        )
    with pytest.raises(EvidenceRequestError, match="EVIDENCE_WINDOW_TOO_LARGE"):
        build_evidence_request(
            trace_id=_TRACE,
            since="169h",
            until=None,
            limit=20,
            require_trace=True,
            now=_NOW,
        )
    with pytest.raises(EvidenceRequestError, match="EVIDENCE_SINCE_INVALID"):
        build_evidence_request(
            trace_id=_TRACE,
            since="",
            until=None,
            limit=20,
            require_trace=True,
            now=_NOW,
        )
    with pytest.raises(EvidenceRequestError, match="EVIDENCE_WINDOW_INVALID"):
        build_evidence_request(
            trace_id=_TRACE,
            since="24h",
            until="0001-01-01T00:00:00Z",
            limit=20,
            require_trace=True,
            now=_NOW,
        )
    for offset in ("+08:60", "-00:60", "+00:99"):
        with pytest.raises(EvidenceRequestError, match="EVIDENCE_UNTIL_INVALID"):
            build_evidence_request(
                trace_id=_TRACE, since="1h", until=f"2026-08-11T12:00:00{offset}",
                limit=20, require_trace=True, now=_NOW + timedelta(days=2),
            )


def test_evidence_request_preserves_microseconds_and_rejects_any_future_until() -> None:
    """所有来源必须共享同一精确边界，且任何未来终点都不得借容差伪装完整。"""

    request = build_evidence_request(
        trace_id=_TRACE,
        since="2026-08-11T11:00:00.123456Z",
        until="2026-08-11T12:00:00.654321Z",
        limit=20,
        require_trace=True,
        now=datetime(2026, 8, 11, 12, 0, 1, tzinfo=UTC),
    )

    assert request.since_text == "2026-08-11T11:00:00.123456Z"
    assert request.until_text == "2026-08-11T12:00:00.654321Z"
    assert request.docker_since == request.since_text
    for offset, expected in (
        ("+23:59", "2026-08-10T12:01:00.123456Z"),
        ("-23:59", "2026-08-12T11:59:00.123456Z"),
    ):
        boundary = build_evidence_request(
            trace_id=_TRACE, since="1h", until=f"2026-08-11T12:00:00.123456789{offset}",
            limit=20, require_trace=True, now=_NOW + timedelta(days=2),
        )
        assert boundary.until_text == expected
    with pytest.raises(EvidenceRequestError, match="EVIDENCE_UNTIL_IN_FUTURE"):
        build_evidence_request(
            trace_id=_TRACE,
            since="1h",
            until="2026-08-11T12:00:00.000001Z",
            limit=20,
            require_trace=True,
            now=_NOW,
        )


@pytest.mark.parametrize(
    "unsafe_trace",
    (
        "aiat_" + "A" * 43,
        "j2ai_" + "a" * 24,
        ".".join(("eyJabcdefghijk", "eyJabcdefghijk", "eyJabcdefghijk")),
    ),
    ids=("access-credential", "service-credential", "jwt-credential"),
)
def test_evidence_request_rejects_credential_shaped_trace(
    unsafe_trace: str,
) -> None:
    """查询入口必须复用中央 Trace 安全合同，不能把凭据原样回显为关联键。"""

    with pytest.raises(EvidenceRequestError, match="EVIDENCE_TRACE_INVALID"):
        build_evidence_request(
            trace_id=unsafe_trace,
            since="1h",
            until=None,
            limit=20,
            require_trace=True,
            now=_NOW,
        )


@pytest.mark.parametrize("unavailable", (None, "old", "current"))
def test_release_windows_share_the_tail_budget_and_report_unavailable_containers(
    unavailable: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """原容器不可读时保留其缺口；按活动绑定取得的行同样消耗总额度。"""
    from deploy import release_log_history as history
    from tests.unit.deployment.test_operator_control import _context

    request = _request()
    spans = [
        (request.since, "old", {"new_backend": {"container_id": "1" * 64, "image_id": "sha256:" + "a" * 64}}),
        (
            _NOW - timedelta(minutes=30),
            "current",
            {"new_backend": {"container_id": "2" * 64, "image_id": "sha256:" + "b" * 64}},
        ),
    ]
    monkeypatch.setattr(history, "_published_sources", lambda *_: spans)

    def records(
        _context: operator.OperatorContext, *, roles: tuple[str, ...], since: str, until: str,
        registered_source: history.ReleaseLogSource | None = None, **_options: object,
    ) -> Iterator[Mapping[str, object]]:
        assert roles == ("backend",) and since <= until
        if registered_source and registered_source.release == unavailable:
            raise OSError("retired")
        release = registered_source.release if registered_source else "current"
        yield {"docker_timestamp": since, "release_id": release, "trace_id": _TRACE}

    reader = history.ReleaseLogReader(request, records)
    docs = list(reader(_context(tmp_path, active_release_id="current"), roles=("backend",),
                       absolute_deadline=time.monotonic() + 3, tail=1 if unavailable == "current" else 10))
    current, older = reader.coverage["backend"]
    assert [doc["release_id"] for doc in docs] == (["current"] if unavailable else ["current", "old"])
    assert current["earliest_visible"] == current["latest_visible"] == docs[0]["docker_timestamp"]
    end, start = older["until"], current["since"]
    assert isinstance(end, str) and isinstance(start, str) and end < start
    if unavailable == "current":
        assert (current["state"], older["state"]) == ("published_container_unavailable", "budget_exhausted")
    else:
        assert (current["state"], older["state"]) == ("read", "unavailable" if unavailable else "read")


def test_stdout_projection_marks_retention_best_effort_and_202_accepted() -> None:
    """stdout 必须公开可见时间边界，并把 202 明确解释为 accepted。"""

    result = collect_stdout_source(
        role="gateway",
        documents=[_accepted_stdout_document("gateway")],
        request=_request(),
        collection_limit=5_000,
    )

    assert result.status["status"] == "partial"
    assert result.status["code"] == "STDOUT_RETENTION_GAP_UNKNOWN"
    assert result.aggregate is not None
    assert result.aggregate["visibility"] == {
        "requested_since": "2026-08-11T11:00:00Z",
        "requested_until": "2026-08-11T12:00:00Z",
        "earliest_visible": "2026-08-11T11:30:00Z",
        "latest_visible": "2026-08-11T11:30:00Z",
        "rotation_gap": "unknown",
        "emission_guarantee": "best_effort",
    }
    metrics = result.aggregate["metrics"]
    assert isinstance(metrics, Mapping)
    metric = metrics["series"]["http.edge"]
    assert metric["observations"] == 1 and metric["outcomes"] == {"success": 1}
    assert sum(metric["duration_buckets"]) == metric["duration_count"] == 1
    details = result.events[0]["details"]
    assert isinstance(details, Mapping)
    assert details["http_disposition"] == "accepted"


def test_stdout_projection_accepts_real_backend_formatter_timestamp() -> None:
    """Uvicorn 启动日志的 ``+00:00`` 发射时间必须按 RFC3339 解析而非引用校验。"""

    record = logging.LogRecord(
        name="uvicorn.error",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Application startup complete.",
        args=(),
        exc_info=None,
    )
    record.created = datetime(2026, 8, 11, 11, 30, tzinfo=UTC).timestamp()
    raw_line = JsonRedactingFormatter().format(record)
    formatted = json.loads(raw_line)
    assert formatted["timestamp"] == "2026-08-11T11:30:00+00:00"
    document = log_streams._redacted_log_event(
        "backend",
        raw_line,
        docker_timestamp="2026-08-11T11:30:00.000000000Z",
        release_id="release-unit",
        trace_id=None,
    )
    assert document is not None

    result = collect_stdout_source(
        role="backend",
        documents=[document],
        request=_request(trace_id=None),
        collection_limit=5_000,
    )

    assert result.status == {
        "status": "partial",
        "code": "STDOUT_RETENTION_GAP_UNKNOWN",
        "scanned": 1,
        "matched": 1,
        "truncated": False,
    }
    assert result.aggregate is not None
    assert result.aggregate["by_kind"] == {"container.output": 1}
    assert result.events == ()


def test_stdout_projection_streams_and_keeps_only_latest_trace_limit() -> None:
    """stdout 来源必须迭代消费，并以固定大小时间窗口保留乱序 trace 明细。"""

    timestamps = (
        "2026-08-11T11:20:00.000000000Z",
        "2026-08-11T11:40:00.000000000Z",
        "2026-08-11T11:30:00.000000000Z",
    )
    consumed = 0

    def documents() -> Iterator[Mapping[str, object]]:
        nonlocal consumed
        for timestamp in timestamps:
            consumed += 1
            yield {**_model_stdout_document("backend"), "docker_timestamp": timestamp}

    result = collect_stdout_source(
        role="backend",
        documents=documents(),
        request=dataclasses.replace(_request(), limit=1),
        collection_limit=5_000,
    )

    assert consumed == 3
    assert result.status["scanned"] == 3
    assert result.status["matched"] == 3
    assert result.detail_truncated is True
    assert len(result.events) == 1
    assert result.events[0]["occurred_at"] == "2026-08-11T11:40:00Z"
    assert result.aggregate is not None
    assert result.aggregate["count"] == 3


def test_stdout_projection_bounds_trace_body_memory_by_complete_event() -> None:
    """支持包字节预算必须保留最新完整事件，不能截断正文或累计全部大事件。"""

    older = {**_model_stdout_document("backend"), "docker_timestamp": "2026-08-11T11:20:00.000000000Z"}
    newer = {**_model_stdout_document("backend"), "docker_timestamp": "2026-08-11T11:40:00.000000000Z"}
    unrestricted = collect_stdout_source(
        role="backend",
        documents=[older, newer],
        request=_request(),
        collection_limit=5_000,
    )
    one_event_budget = len(canonical_json_bytes([unrestricted.events[-1]]))

    bounded = collect_stdout_source(
        role="backend",
        documents=[older, newer],
        request=_request(),
        collection_limit=5_000,
        detail_maximum_bytes=one_event_budget,
    )

    assert bounded.detail_truncated is True
    assert len(bounded.events) == 1
    assert bounded.events[0] == unrestricted.events[-1]


def test_unified_collector_applies_fixed_detail_budget_to_normal_trace_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通 trace 查询与支持包必须共享固定字节边界，不能仅靠事件条数累计大正文。"""

    older = {**_model_stdout_document("backend"), "docker_timestamp": "2026-08-11T11:20:00.000000000Z"}
    newer = {**_model_stdout_document("backend"), "docker_timestamp": "2026-08-11T11:40:00.000000000Z"}
    unrestricted = collect_stdout_source(
        role="backend",
        documents=[older, newer],
        request=_request(),
        collection_limit=5_000,
        detail_maximum_bytes=1024 * 1024,
    )
    one_event_budget = len(canonical_json_bytes([unrestricted.events[-1]]))
    monkeypatch.setattr(evidence_control, "MAX_EVIDENCE_DETAIL_BYTES", one_event_budget)
    empty_state = StorageGenerationStateProjection(
        revision=0,
        phase=StoragePhase.EMPTY,
        prepared=None,
        active=None,
    )

    def collect_logs(
        *_args: object,
        roles: Sequence[str],
        **_kwargs: object,
    ) -> list[Mapping[str, object]]:
        return [older, newer] if roles == ("backend",) else []

    document = collect_evidence_document(
        _EvidenceContext(tmp_path),
        runner=_UnusedRunner(),
        request=_request(),
        registration={
            "compliant": False,
            "active_plan_id": None,
            "run_status": None,
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
        },
        runtime_config=_runtime_config(),
        collect_logs=collect_logs,
        read_storage_state=lambda _root: empty_state,
        include_events=True,
    )

    events = document["events"]
    assert isinstance(events, list)
    assert events == [unrestricted.events[-1]]
    completeness = document["completeness"]
    assert isinstance(completeness, Mapping)
    assert "EVIDENCE_RESULT_TRUNCATED" in completeness["reasons"]


def test_stdout_projection_discards_invalid_rows_without_losing_safe_events() -> None:
    """单条 wrapper、payload 或时间损坏只使 stdout 部分可用，不得泄露原记录。"""

    sensitive_text = (
        "private-marker=synthetic-evidence-row "
        "https://private.invalid/raw C:\\private\\trace.txt prompt=confidential"
    )
    base_document = {
        "schema": DEPLOYMENT_LOG_EVENT_SCHEMA,
        "service": "backend",
        "docker_timestamp": "2026-08-11T11:31:00.000000000Z",
        "event": {"message": sensitive_text},
        "truncated": False,
    }
    unsafe_reference_document = _model_stdout_document("backend")
    unsafe_reference_event = unsafe_reference_document["event"]
    assert isinstance(unsafe_reference_event, Mapping)
    documents: list[Mapping[str, object]] = [
        {**base_document, "schema": "lyraflockDeploymentLogEvent/invalid"},
        _model_stdout_document("backend"),
        {
            **base_document,
            "event": {"message": sensitive_text, "attempt_count": "one"},
        },
        {**base_document, "docker_timestamp": "not-a-timestamp"},
        {
            **base_document,
            "event": {"timestamp": "not-a-timestamp", "message": sensitive_text},
        },
        {
            **base_document,
            "event": {"message": sensitive_text, "prompt": sensitive_text},
        },
        {
            **unsafe_reference_document,
            "event": {
                **unsafe_reference_event,
                "span_id": "aiat_" + "A" * 43,
            },
        },
    ]

    result = collect_stdout_source(
        role="backend",
        documents=documents,
        request=_request(trace_id=None),
        collection_limit=5_000,
    )

    assert result.status == {
        "status": "partial",
        "code": "STDOUT_EVENT_INVALID",
        "scanned": 7,
        "matched": 4,
        "truncated": True,
    }
    assert result.window_status == result.status
    assert result.aggregate is not None
    assert result.aggregate["count"] == 4
    assert result.aggregate["by_kind"] == {
        "container.output": 2,
        "model.generation.completed": 2,
    }
    exported = json.dumps(
        {
            "status": result.status,
            "window_status": result.window_status,
            "aggregate": result.aggregate,
            "events": result.events,
        },
        ensure_ascii=False,
    )
    for forbidden in (
        sensitive_text,
        "synthetic-evidence-row",
        "private.invalid",
        "C:\\private\\trace.txt",
        "prompt=confidential",
    ):
        assert forbidden not in exported


def test_stdout_keeps_complete_v3_event_context() -> None:
    """v3 trace 明细保留机器合同允许的完整嵌套事件字段。"""

    valid = dict(_model_stdout_document("backend"))
    raw_valid_event = valid.get("event")
    assert isinstance(raw_valid_event, Mapping)
    valid_event = dict(raw_valid_event)
    valid_event["message"] = "ordinary diagnostic text"
    valid["event"] = valid_event
    extended = dict(_model_stdout_document("backend"))
    raw_extended_event = extended.get("event")
    assert isinstance(raw_extended_event, Mapping)
    extended_event = dict(raw_extended_event)
    extended_event["operation_kind"] = "tool.resolution"
    extended_event["message"] = "complete nested context"
    extended["event"] = extended_event

    result = collect_stdout_source(
        role="backend",
        documents=[extended, valid],
        request=_request(),
        collection_limit=5_000,
    )

    assert result.status["code"] == "STDOUT_RETENTION_GAP_UNKNOWN"
    assert result.aggregate is not None
    assert result.aggregate["by_kind"] == {"model.generation.completed": 2}
    assert len(result.events) == 2
    exported = json.dumps(result.events)
    assert "ordinary diagnostic text" in exported
    assert "complete nested context" in exported


def test_stdout_accepts_safe_unknown_event_identity_as_diagnostic_metadata() -> None:
    """v3 按安全事件名聚合，汇总请求不返回自由消息正文。"""

    document = {
        "schema": DEPLOYMENT_LOG_EVENT_SCHEMA,
        "service": "backend",
        "docker_timestamp": "2026-08-11T11:31:00.000000000Z",
        "event": {
            "timestamp": "2026-08-11T11:31:00+00:00",
            "level": "info",
            "logger": "custom.runtime",
            "event_name": "startup",
            "message": "must not become container output",
        },
        "truncated": False,
    }

    result = collect_stdout_source(
        role="backend",
        documents=[document],
        request=_request(trace_id=None),
        collection_limit=5_000,
    )

    assert result.status == {
        "status": "partial",
        "code": "STDOUT_RETENTION_GAP_UNKNOWN",
        "scanned": 1,
        "matched": 1,
        "truncated": False,
    }
    assert result.events == ()
    assert result.aggregate is not None
    assert result.aggregate["count"] == 1
    assert result.aggregate["by_kind"] == {"startup": 1}


def test_stdout_projection_never_swallows_global_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全局 deadline 必须在单条损坏容错之外终止来源采集。"""

    monkeypatch.setattr("deploy.evidence_sources.time.monotonic", lambda: 10.0)
    invalid_document = {
        "schema": "lyraflockDeploymentLogEvent/invalid",
        "service": "backend",
        "docker_timestamp": "not-a-timestamp",
        "event": {"message": "ignored"},
        "truncated": False,
    }

    with pytest.raises(EvidenceSourceError, match="EVIDENCE_DEADLINE_EXCEEDED"):
        collect_stdout_source(
            role="backend",
            documents=[invalid_document],
            request=_request(trace_id=None),
            collection_limit=5_000,
            deadline=10.0,
        )


def test_docker_log_cleanup_wait_is_bounded_by_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有限日志收尾不得在全局期限之后为 wait/kill 重新追加固定等待。"""

    monkeypatch.setattr("deploy.log_streams.time.monotonic", lambda: 10.0)

    assert log_streams._remaining_log_process_wait(None) == 5.0
    assert log_streams._remaining_log_process_wait(20.0) == 5.0
    assert log_streams._remaining_log_process_wait(11.25) == 1.25
    assert log_streams._remaining_log_process_wait(10.0) == 0.0
    assert log_streams._remaining_log_process_wait(9.0) == 0.0


def test_postgres_retention_index_window_uses_exact_microseconds() -> None:
    """保留索引候选窗必须覆盖固定七天写入与中央允许的全部时区偏移。"""

    assert evidence_sources._retention_expiry_window(
        _request(),
        retention_seconds=AUDIT_RETENTION_SECONDS,
    ) == (
        utc_microseconds(_request().since + timedelta(days=7)),
        utc_microseconds(_request().until + timedelta(days=7)),
    )
    assert operator._active_retention_seconds(str(AUDIT_RETENTION_SECONDS)) == AUDIT_RETENTION_SECONDS
    for inconsistent in (
        AUDIT_RETENTION_SECONDS - 1,
        AUDIT_RETENTION_SECONDS + 1,
    ):
        assert operator._active_retention_seconds(str(inconsistent)) is None
        with pytest.raises(ValueError, match="固定七天"):
            evidence_sources._retention_expiry_window(
                _request(),
                retention_seconds=inconsistent,
            )


@pytest.mark.integration
def test_postgres_audit_window_keeps_microsecond_and_max_offset_boundaries(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """索引候选后的整数微秒裁决必须排除一微秒外记录并保留正十四小时边界。"""

    _seed_accounts(postgres_test_databases["wb_identity"], (
        (21, _TRACE, "2026-08-12T01:00:00.123455+14:00"),
        (22, _TRACE, "2026-08-12T01:00:00.123456+14:00"),
        (23, _TRACE, "2026-08-12T02:00:00.654321+14:00"),
    ))
    request = dataclasses.replace(
        _request(),
        since=datetime(2026, 8, 11, 11, 0, 0, 123456, tzinfo=UTC),
        until=datetime(2026, 8, 11, 12, 0, 0, 654321, tzinfo=UTC),
        limit=1,
    )

    result = collect_account_postgres_source(
        postgres_test_databases["identity_reader"].profile,
        request=request,
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )

    assert result.aggregate is not None
    assert result.aggregate["count"] == 2
    assert result.status["scanned"] == 2
    assert result.detail_truncated is True
    assert len(result.events) == 1
    assert result.events[0]["occurred_at"] == "2026-08-11T12:00:00.654321Z"


@pytest.mark.integration
def test_trace_postgres_projection_is_read_only_and_omits_identity_material(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """认证与业务审计查询只返回审计安全字段，不返回主体、token 或对象绑定。"""

    _seed_accounts(postgres_test_databases["wb_identity"], (
        (1, _TRACE, "2026-08-11T11:20:00+00:00"),
        (2, _TRACE, "2026-08-12T01:50:00+14:00"),
        (3, "trace-other-window-event", "2026-08-11T11:55:00+00:00"),
    ))
    conversation_database = postgres_test_databases["app_core"]
    _seed_audit(
        conversation_database,
        "app_core.business_audit_events",
        (
            "authorization_space_ref",
            "audit_ref",
            "event_type",
            "result",
            "operation_id",
            "trace_id",
            "credential_ref",
            "auth_session_ref",
            "principal_id",
            "org_context_ref",
            "department_id",
            "permission_epoch",
            "object_ref",
            "error_code",
            "http_status",
            "requested_scope_state",
            "created_at",
            "retention_expires_at",
        ),
        [
            (
                "authorization-secret",
                "aud_00000000000000000000000000000001",
                "conversation_create_denied",
                "denied",
                "businessWorkbenchCreateConversation",
                _TRACE,
                "token-secret",
                "session-secret",
                "principal-secret",
                "organization-secret",
                "department-secret",
                "permission-secret",
                "conversation-secret",
                "SCOPE_DENIED",
                403,
                "expanded",
                "2026-08-11T11:25:00+00:00",
                "2026-08-18T11:25:00+00:00",
            ),
            (
                "authorization-secret",
                "aud_00000000000000000000000000000002",
                "conversation_create_denied",
                "denied",
                "businessWorkbenchCreateConversation",
                _TRACE,
                "token-secret",
                "session-secret",
                "principal-secret",
                "organization-secret",
                "department-secret",
                "permission-secret",
                "conversation-secret",
                "SCOPE_DENIED",
                403,
                "expanded",
                "2026-08-10T21:35:00-14:00",
                "2026-08-17T21:35:00-14:00",
            ),
        ],
    )

    auth_before = _audit_snapshot(postgres_test_databases["identity_reader"])
    conversation_before = _audit_snapshot(postgres_test_databases["core_reader"])
    auth = collect_account_postgres_source(
        postgres_test_databases["identity_reader"].profile,
        request=_request(),
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )
    latest_auth = collect_account_postgres_source(
        postgres_test_databases["identity_reader"].profile,
        request=dataclasses.replace(_request(), limit=1),
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )
    conversation = collect_conversation_postgres_source(
        postgres_test_databases["core_reader"].profile,
        request=_request(),
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )
    latest_conversation = collect_conversation_postgres_source(
        postgres_test_databases["core_reader"].profile,
        request=dataclasses.replace(_request(), limit=1),
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )
    serialized = json.dumps([auth.events, conversation.events], ensure_ascii=False)

    assert _audit_snapshot(postgres_test_databases["identity_reader"]) == auth_before
    assert _audit_snapshot(postgres_test_databases["core_reader"]) == conversation_before
    assert "aa_00000000000000000000000000000001" in serialized
    latest_details = latest_auth.events[0]["details"]
    assert isinstance(latest_details, Mapping)
    assert latest_details["audit_ref"] == "aa_00000000000000000000000000000002"
    assert latest_auth.aggregate is not None
    assert latest_auth.aggregate["count"] == 3
    assert all(event["trace_id"] == _TRACE for event in latest_auth.events)
    assert latest_auth.detail_truncated is True
    assert latest_auth.status["status"] == "partial"
    assert latest_auth.status["code"] == "ACCOUNT_AUDIT_DETAIL_TRUNCATED"
    assert latest_auth.status["scanned"] == 3
    assert latest_auth.status["matched"] == 1
    assert latest_auth.window_status is not None
    assert latest_auth.window_status["status"] == "complete"
    assert latest_conversation.detail_truncated is True
    assert latest_conversation.status["status"] == "partial"
    assert latest_conversation.status["code"] == "BUSINESS_AUDIT_DETAIL_TRUNCATED"
    assert latest_conversation.status["scanned"] == 2
    assert latest_conversation.status["matched"] == 1
    assert latest_conversation.window_status is not None
    assert latest_conversation.window_status["status"] == "complete"
    assert "aud_00000000000000000000000000000001" in serialized
    for forbidden in (
        "secret-subject-digest",
        "authorization-secret",
        "token-secret",
        "principal-secret",
        "organization-secret",
        "conversation-secret",
    ):
        assert forbidden not in serialized


@pytest.mark.integration
def test_trace_postgres_sources_keep_detail_and_window_matched_counts(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """同次两个审计来源的读取须同时保留 trace 命中数与未过滤窗口命中数。"""

    _seed_accounts(postgres_test_databases["wb_identity"], (
        (11, _TRACE, "2026-08-11T11:20:00+00:00"),
        (12, "trace-other-window-event", "2026-08-11T11:40:00+00:00"),
    ))
    conversation_database = postgres_test_databases["app_core"]
    _seed_audit(
        conversation_database,
        "app_core.business_audit_events",
        (
            "audit_ref",
            "event_type",
            "result",
            "operation_id",
            "trace_id",
            "error_code",
            "http_status",
            "requested_scope_state",
            "created_at",
            "retention_expires_at",
        ),
        [
            *(
                (
                    "aud_00000000000000000000000000000011",
                    "conversation_create_denied",
                    "denied",
                    "businessWorkbenchCreateConversation",
                    _TRACE,
                    "SCOPE_DENIED",
                    403,
                    "expanded",
                    "2026-08-11T11:25:00+00:00",
                    "2026-08-18T11:25:00+00:00",
                ),
                (
                    "aud_00000000000000000000000000000012",
                    "conversation_create_denied",
                    "denied",
                    "businessWorkbenchCreateConversation",
                    "trace-other-window-event",
                    "SCOPE_DENIED",
                    403,
                    "expanded",
                    "2026-08-11T11:45:00+00:00",
                    "2026-08-18T11:45:00+00:00",
                ),
            )
        ],
    )

    auth = collect_account_postgres_source(
        postgres_test_databases["identity_reader"].profile,
        request=_request(),
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )
    conversation = collect_conversation_postgres_source(
        postgres_test_databases["core_reader"].profile,
        request=_request(),
        coverage_since=_EXACT_RETENTION_COVERAGE,
        retention_seconds=AUDIT_RETENTION_SECONDS,
    )
    assert auth.window_status is not None
    assert conversation.window_status is not None
    assert auth.status["matched"] == conversation.status["matched"] == 1
    assert auth.window_status["matched"] == conversation.window_status["matched"] == 2
    assert auth.aggregate is not None and auth.aggregate["count"] == 2
    assert conversation.aggregate is not None and conversation.aggregate["count"] == 2

    snapshot: dict[str, object] = {
        "schema": EVIDENCE_QUERY_SCHEMA,
        "collection_id": "evc_postgres_window_counts",
        "generated_at": "2026-08-11T12:00:00Z",
        "release": None,
        "query": {
            "since": "2026-08-11T11:00:00Z",
            "until": "2026-08-11T12:00:00Z",
            "trace_id": _TRACE,
            "limit": 20,
        },
        "aggregate_scope": "window",
        "completeness": {
            "collection_status": "complete",
            "emission_guarantee": "best_effort",
            "reasons": [],
        },
        "window_completeness": {
            "collection_status": "complete",
            "emission_guarantee": "best_effort",
            "reasons": [],
        },
        "sources": {
            auth.name: dict(auth.status),
            conversation.name: dict(conversation.status),
        },
        "window_sources": {
            auth.name: dict(auth.window_status),
            conversation.name: dict(conversation.window_status),
        },
        "aggregates": {
            auth.name: dict(auth.aggregate),
            conversation.name: dict(conversation.aggregate),
        },
        "events": [*auth.events, *conversation.events],
    }
    summary = project_evidence_summary(snapshot)

    summary_sources = summary["sources"]
    trace_sources = snapshot["sources"]
    assert isinstance(summary_sources, Mapping)
    assert isinstance(trace_sources, Mapping)
    for source_name in ("account_postgres", "conversation_postgres"):
        summary_source = summary_sources[source_name]
        trace_source = trace_sources[source_name]
        assert isinstance(summary_source, Mapping)
        assert isinstance(trace_source, Mapping)
        assert summary_source["matched"] == 2
        assert trace_source["matched"] == 1


def test_window_completeness_ignores_trace_detail_clipping() -> None:
    """trace 明细截断只能使 query partial，全窗口 summary 仍按同轮窗口状态判定。"""

    result = evidence_sources.EvidenceSourceResult(
        name="account_postgres",
        status={
            "status": "partial",
            "code": "ACCOUNT_AUDIT_DETAIL_TRUNCATED",
            "scanned": 2,
            "matched": 1,
            "truncated": True,
        },
        aggregate={"count": 2, "by_kind": {"token_confirmed": 2}},
        detail_truncated=True,
        window_status={
            "status": "complete",
            "scanned": 2,
            "matched": 2,
            "truncated": False,
        },
    )

    detail = evidence_control._completeness_document([result], truncated=True)
    window = evidence_control._completeness_document(
        [result],
        truncated=False,
        use_window_status=True,
    )
    snapshot: dict[str, object] = {
        "schema": EVIDENCE_QUERY_SCHEMA,
        "collection_id": "evc_detail_clipped_window_complete",
        "generated_at": "2026-08-11T12:00:00Z",
        "release": None,
        "query": {
            "since": "2026-08-11T11:00:00Z",
            "until": "2026-08-11T12:00:00Z",
            "trace_id": _TRACE,
            "limit": 1,
        },
        "aggregate_scope": "window",
        "completeness": detail,
        "window_completeness": window,
        "sources": {result.name: dict(result.status)},
        "window_sources": {result.name: dict(result.window_status or result.status)},
        "aggregates": {result.name: dict(result.aggregate or {})},
        "events": [],
    }

    summary = project_evidence_summary(snapshot)

    assert detail["collection_status"] == "partial"
    assert detail["reasons"] == [
        "ACCOUNT_AUDIT_DETAIL_TRUNCATED",
        "EVIDENCE_RESULT_TRUNCATED",
    ]
    assert window["collection_status"] == "complete"
    assert window["reasons"] == []
    assert summary["completeness"] == window


def test_summary_projection_requires_same_snapshot_window_completeness() -> None:
    """summary 不得退回 trace 明细完整性并把截断查询误报为窗口口径。"""

    snapshot = {
        "schema": EVIDENCE_QUERY_SCHEMA,
        "collection_id": "evc_missing_window_completeness",
        "generated_at": "2026-08-11T12:00:01Z",
        "query": {
            "since": "2026-08-11T11:00:00Z",
            "until": "2026-08-11T12:00:00Z",
            "trace_id": _TRACE,
        },
        "completeness": {
            "collection_status": "partial",
            "emission_guarantee": "best_effort",
            "reasons": ["EVIDENCE_RESULT_TRUNCATED"],
        },
        "window_sources": {},
        "aggregates": {},
    }

    with pytest.raises(ValueError, match="summary 派生合同"):
        project_evidence_summary(snapshot)


@pytest.mark.parametrize(
    ("query", "generated_at"),
    (
        ({"until": "2026-08-11T12:00:00Z"}, "2026-08-11T12:00:01Z"),
        ({"since": "2026-08-11T11:00:00Z"}, "2026-08-11T12:00:01Z"),
        (
            {"since": "2026-08-11T13:00:00Z", "until": "2026-08-11T12:00:00Z"},
            "2026-08-11T13:00:01Z",
        ),
        (
            {"since": "2026-08-11T11:00:00Z", "until": "2026-08-11T12:00:00Z"},
            "not-a-timestamp",
        ),
    ),
)
def test_summary_projection_rejects_missing_or_incoherent_window(
    query: Mapping[str, object],
    generated_at: str,
) -> None:
    """summary 只能从同一采集生成的完整、有效且有序窗口派生。"""

    snapshot = {
        "schema": EVIDENCE_QUERY_SCHEMA,
        "collection_id": "evc_window_contract",
        "generated_at": generated_at,
        "release": None,
        "query": query,
        "window_completeness": {},
        "window_sources": {},
        "aggregates": {},
    }

    with pytest.raises(ValueError, match="summary 派生合同"):
        project_evidence_summary(snapshot)


@pytest.mark.parametrize(
    "event_name",
    (
        "model.generation.completed",
        "model.gateway.phase",
        "model.provider.request",
        "model.provider.response",
    ),
)
def test_unified_collector_exposes_source_status_and_window_aggregate(tmp_path: Path, event_name: str) -> None:
    """保留当前与历史 stdout 事件和同次窗口聚合，summary 不包含模型调用汇总。"""

    empty_state = StorageGenerationStateProjection(
        revision=0,
        phase=StoragePhase.EMPTY,
        prepared=None,
        active=None,
    )
    release_root = tmp_path / "release-a"
    (release_root / "release").mkdir(parents=True)
    source_manifest = Path(__file__).resolve().parents[3] / "release" / "current.json"
    source_identity = load_release_identity(source_manifest)
    (release_root / "release" / "current.json").write_bytes(source_manifest.read_bytes())

    def collect_logs(*_args: object, roles: Sequence[str], **_kwargs: object) -> list[Mapping[str, object]]:
        role = roles[0]
        assert _kwargs["trace_id"] is None
        if role != "backend":
            return []
        documents: list[Mapping[str, object]] = []
        for trace_id in (_TRACE, "trace-other-window-event"):
            document = dict(_model_stdout_document(role, trace_id=trace_id))
            event = document["event"]
            assert isinstance(event, dict)
            document["event"] = event | {"event_name": event_name}
            documents.append(document)
        return documents

    document = collect_evidence_document(
        _EvidenceContext(tmp_path, release_root),
        runner=_UnusedRunner(),
        request=_request(),
        registration={
            "compliant": False,
            "active_plan_id": None,
            "run_status": None,
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
        },
        runtime_config=_runtime_config(),
        collect_logs=collect_logs,
        read_storage_state=lambda _root: empty_state,
        include_events=True,
    )

    completeness = document["completeness"]
    assert isinstance(completeness, Mapping)
    assert completeness["collection_status"] == "partial"
    assert completeness["emission_guarantee"] == "best_effort"
    sources = document["sources"]
    assert isinstance(sources, dict)
    assert set(sources) == {
        "release_identity",
        "stdout.backend",
        "stdout.gateway",
        "account_postgres",
        "conversation_postgres",
    }
    release = document["release"]
    assert isinstance(release, Mapping)
    assert release["knowledge_base_contract"] == source_identity.module_versions.knowledge_base_contract
    assert document["aggregate_scope"] == "window"
    events = document["events"]
    assert isinstance(events, list)
    assert len(events) == 1
    first_event = events[0]
    assert isinstance(first_event, Mapping)
    assert first_event["kind"] == event_name
    aggregates = document["aggregates"]
    assert isinstance(aggregates, Mapping)
    backend_aggregate = aggregates["stdout.backend"]
    assert isinstance(backend_aggregate, Mapping)
    assert backend_aggregate["count"] == 2
    assert backend_aggregate["by_kind"] == {event_name: 2}
    collection_id = document["collection_id"]
    assert isinstance(collection_id, str) and collection_id.startswith("evc_")
    projected_summary = project_evidence_summary(document)
    assert projected_summary["collection_id"] == collection_id
    assert projected_summary["aggregate_scope"] == "window"
    summary_query = projected_summary["query"]
    assert isinstance(summary_query, Mapping)
    assert "trace_id" not in summary_query
    assert "events" not in projected_summary
    assert document["schema"] == "lyraflockEvidenceQuery/v7"
    assert projected_summary["schema"] == "lyraflockEvidenceSummary/v7"
    summary_fields = {
        "schema",
        "collection_id",
        "generated_at",
        "release",
        "query",
        "aggregate_scope",
        "completeness",
        "sources",
        "aggregates",
    }
    assert set(projected_summary) == summary_fields
    assert set(document) == summary_fields | {"window_completeness", "window_sources", "events"}
    assert projected_summary["aggregates"] == document["aggregates"]
    assert projected_summary["sources"] == document["window_sources"]
    # 只接受当前查询 Schema 派生摘要；旧版、未知版和其他记录类型均拒绝。
    for schema in ("lyraflockEvidenceQuery/v6", "lyraflockEvidenceQuery/v8", "lyraflockEvidenceSummary/v7"):
        with pytest.raises(ValueError, match="summary 派生合同"):
            project_evidence_summary(dict(document) | {"schema": schema})


def test_unified_collector_orders_variable_precision_timestamps_by_utc_instant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全局 limit 必须保留真实较新事件，不能按 RFC3339 文本的小数位形态排序。"""

    class FrozenDateTime(datetime):
        """让采集时间包含微秒，验证 generated_at 复用同一 UTC formatter。"""

        @classmethod
        def now(cls, tz: object = None) -> FrozenDateTime:
            del tz
            return cls(2026, 8, 11, 12, 0, 0, 123456, tzinfo=UTC)

    monkeypatch.setattr(evidence_control, "datetime", FrozenDateTime)

    exact = json.loads(json.dumps(_model_stdout_document("backend")))
    fractional = json.loads(json.dumps(_model_stdout_document("backend")))
    fractional["docker_timestamp"] = "2026-08-11T11:30:00.100000000Z"
    fractional_event = fractional["event"]
    assert isinstance(fractional_event, dict)
    fractional_event["duration_ms"] = 200

    def collect_logs(
        *_args: object,
        roles: Sequence[str],
        **_kwargs: object,
    ) -> list[Mapping[str, object]]:
        return [fractional, exact] if roles == ("backend",) else []

    empty_state = StorageGenerationStateProjection(
        revision=0,
        phase=StoragePhase.EMPTY,
        prepared=None,
        active=None,
    )
    document = collect_evidence_document(
        _EvidenceContext(tmp_path),
        runner=_UnusedRunner(),
        request=dataclasses.replace(_request(), limit=1),
        registration={
            "compliant": False,
            "active_plan_id": None,
            "run_status": None,
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
        },
        runtime_config=_runtime_config(),
        collect_logs=collect_logs,
        read_storage_state=lambda _root: empty_state,
        include_events=True,
    )

    events = document["events"]
    assert isinstance(events, list) and len(events) == 1
    assert document["generated_at"] == "2026-08-11T12:00:00.123456Z"
    assert events[0]["occurred_at"] == "2026-08-11T11:30:00.100000Z"
    details = events[0]["details"]
    assert isinstance(details, Mapping)
    assert details["duration_ms"] == 200


def test_evidence_global_deadline_is_shared_and_degrades_remaining_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker 用剩余预算；耗尽后其他来源不得各自重开超时窗口。"""

    class Clock:
        value = 0.0

        def __call__(self) -> float:
            return self.value

    clock = Clock()
    monkeypatch.setattr("deploy.evidence_control.time.monotonic", clock)
    monkeypatch.setattr("deploy.evidence_sources.time.monotonic", clock)
    observed_timeouts: list[float] = []
    observed_deadlines: list[float] = []

    def exhaust_logs(
        *_args: object,
        timeout_seconds: float,
        absolute_deadline: float,
        **_kwargs: object,
    ) -> list[Mapping[str, object]]:
        observed_timeouts.append(timeout_seconds)
        observed_deadlines.append(absolute_deadline)
        clock.value = 6.0
        raise TimeoutError

    empty_state = StorageGenerationStateProjection(
        revision=0,
        phase=StoragePhase.EMPTY,
        prepared=None,
        active=None,
    )
    document = collect_evidence_document(
        _EvidenceContext(tmp_path),
        runner=_UnusedRunner(),
        request=_request(),
        registration={
            "compliant": False,
            "active_plan_id": None,
            "run_status": None,
            "code": "ACTIVE_RELEASE_UNAVAILABLE",
        },
        runtime_config=_runtime_config(),
        collect_logs=exhaust_logs,
        read_storage_state=lambda _root: empty_state,
        include_events=True,
    )

    assert observed_timeouts == [pytest.approx(5.0 / (len(DEPLOYMENT_SERVICE_ROLES) + 1))]
    assert observed_deadlines == observed_timeouts
    sources = document["sources"]
    assert isinstance(sources, dict)
    for name in (
        "stdout.backend",
        "stdout.gateway",
        "account_postgres",
        "conversation_postgres",
    ):
        assert sources[name]["code"] == "EVIDENCE_DEADLINE_EXCEEDED"
    completeness = document["completeness"]
    assert isinstance(completeness, Mapping)
    reasons = completeness["reasons"]
    assert isinstance(reasons, list)
    assert "EVIDENCE_DEADLINE_EXCEEDED" in reasons


def test_evidence_machine_and_operator_routes_and_partial_exit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """flat 机器路由保持单行 JSON，lyfk 使用 evidence/query 嵌套路由。"""

    machine = cli_commands.build_parser().parse_args(["evidence-query", "--trace-id", _TRACE, "--limit", "12"])
    operator = cli_commands.build_operator_parser().parse_args(["evidence", "summary", "--since", "2h"])
    assert machine.command_spec.name == "evidence-query"
    assert machine.limit == 12
    assert operator.command_spec.name == "evidence-summary"
    assert operator.operator_mode is True

    partial_document = {
        "schema": EVIDENCE_SUMMARY_SCHEMA,
        "completeness": {
            "collection_status": "partial",
            "emission_guarantee": "best_effort",
            "reasons": ["STDOUT_RETENTION_GAP_UNKNOWN"],
        },
    }
    replacement = tuple(
        dataclasses.replace(
            spec,
            handler=lambda _args, _runner: CliDocumentResult(
                EVIDENCE_SUMMARY_SCHEMA,
                partial_document,
            ),
        )
        if spec.name == "evidence-summary"
        else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(cli_dependency_local_io, "require_linux_root_host", lambda: None)

    assert deployment_cli.main(["evidence-summary"]) == 1
    output = capsys.readouterr().out
    assert output.count("\n") == 1
    assert json.loads(output)["completeness"]["collection_status"] == "partial"


def test_partial_support_bundle_receipt_returns_partial_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """支持包已经创建但材料不完整时，回执与退出码都不得冒充完整成功。"""

    receipt = {
        "schema": "lyraflockSupportBundle/v3",
        "created": True,
        "collection_status": "partial",
        "emission_guarantee": "best_effort",
    }
    replacement = tuple(
        dataclasses.replace(
            spec,
            handler=lambda _args, _runner: CliDocumentResult(
                "lyraflockSupportBundle/v3",
                receipt,
            ),
        )
        if spec.name == "support-bundle"
        else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    monkeypatch.setattr(cli_dependency_local_io, "require_linux_root_host", lambda: None)

    assert deployment_cli.main(["support-bundle", "--output", str(tmp_path / "support.tar.gz")]) == 1
    assert json.loads(capsys.readouterr().out)["collection_status"] == "partial"
