"""集中写入只含 trace、span、状态、可选耗时和闭集安全维度的结构化运行事件。

本模块提供非 HTTP 操作生命周期的统一写入入口；HTTP 生命周期由 ``access.py`` 的类型化入口独占。
生命周期事件保留闭集状态与操作维度；普通诊断沿同一 ``DiagnosticEmitter`` 只写登记的元数据，
不复制用户原文、业务材料、prompt 或原始响应；异常仅保留类型与安全代码位置。
随机源、时钟、校验、格式化和日志输出故障均不得改变业务结果。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import Token
from dataclasses import dataclass, field

from agent_contracts.foundation.references import is_structured_log_reference
from agent_contracts.observability.diagnostics import DiagnosticEvent, ExceptionDiagnostic
from agent_contracts.observability.http import (
    STRUCTURED_OBSERVATION_INTEGER_FIELDS,
    STRUCTURED_OBSERVATION_STRING_FIELDS,
    HttpFailureStage,
    OperationKind,
    OperationStatus,
    is_valid_operation_lifecycle_event,
    operation_event_name,
)
from agent_contracts.observability.http_envelope import MAX_HTTP_LOG_INTEGER, is_safe_http_machine_value_v1
from agent_contracts.observability.trace_context import new_span_id
from app.observability.diagnostics import emit_diagnostic
from app.observability.health import (
    ObservabilityEmitResult,
    record_observability_result,
)
from app.observability.tracing import (
    bind_current_operation_span_id,
    get_current_parent_span_id,
    reset_current_operation_span_id,
)
from app.schemas.common import validate_wire_safe_reference_text

_monotonic_ns = time.perf_counter_ns


def try_new_span_id() -> str | None:
    """尝试生成 Span；随机源故障时放弃该次观测而不影响业务调用。

    返回:
        str | None: 成功时返回新的本地 Span 标识；随机源或格式化故障时返回 ``None``。
    """

    try:
        span_id = new_span_id()
    except Exception:
        record_observability_result(ObservabilityEmitResult.ID_FAILURE)
        return None
    if not is_structured_log_reference("span_id", span_id):
        record_observability_result(ObservabilityEmitResult.ID_FAILURE)
        return None
    return span_id


def try_monotonic_start_ns() -> int | None:
    """尝试读取非负单调纳秒起点；时钟异常或返回类型非法时记录健康分类并降级。

    返回:
        int | None: 成功时返回非负单调时钟纳秒值；读取异常或值非法时返回 ``None``。
    """

    try:
        observed = _monotonic_ns()
    except Exception:
        record_observability_result(ObservabilityEmitResult.CLOCK_FAILURE)
        return None
    if type(observed) is not int or observed < 0:
        record_observability_result(ObservabilityEmitResult.CLOCK_FAILURE)
        return None
    return observed


def try_monotonic_duration_ms(started_at_ns: int | None) -> int | None:
    """尝试计算非负毫秒耗时；缺少起点、时钟故障或回退时返回空值。

    参数:
        started_at_ns（int | None）表示同一单调时钟取得的起始纳秒；``None`` 表示起点读取已失败。

    返回:
        int | None: 成功时返回向下取整的非负毫秒数；缺少起点、类型非法、读取故障或时钟回退时
        返回 ``None``。
    """

    if started_at_ns is None:
        return None
    if type(started_at_ns) is not int or started_at_ns < 0:
        record_observability_result(ObservabilityEmitResult.CLOCK_FAILURE)
        return None
    try:
        finished_at_ns = _monotonic_ns()
    except Exception:
        record_observability_result(ObservabilityEmitResult.CLOCK_FAILURE)
        return None
    if type(finished_at_ns) is not int or finished_at_ns < started_at_ns:
        record_observability_result(ObservabilityEmitResult.CLOCK_FAILURE)
        return None
    return (finished_at_ns - started_at_ns) // 1_000_000


@dataclass(frozen=True, slots=True)
class OperationLifecycleEvent:
    """一条非 HTTP 操作开始态或终态的强类型事实。"""

    trace_id: str
    span_id: str
    operation_kind: OperationKind
    status: OperationStatus
    parent_span_id: str | None = None
    duration_ms: int | None = None
    failure_stage: HttpFailureStage | None = None
    failure_reason: str | None = None
    error_code: str | None = None
    exception: BaseException | ExceptionDiagnostic | None = field(default=None, repr=False)
    fields: Mapping[str, str | int | None] = field(default_factory=dict, repr=False)


def emit_operation_lifecycle_event(event: OperationLifecycleEvent) -> ObservabilityEmitResult:
    """尽力写入一条已投影的非 HTTP 操作生命周期事件。

    参数:
        event（OperationLifecycleEvent）表示由类型化上下文形成的开始态或终态事实。

    返回:
        ObservabilityEmitResult: 入队返回 QUEUED，同步流写入并刷新后返回 ACCEPTED。
        字段关系、级别过滤或输出故障返回相应固定分类，且不改变业务控制流。
    """

    try:
        diagnostic_event = _project_operation_lifecycle_event(event)
    except Exception:
        return record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
    return emit_diagnostic(diagnostic_event)


def _project_operation_lifecycle_event(
    event: OperationLifecycleEvent,
) -> DiagnosticEvent:
    """校验非 HTTP 生命周期核心关系并生成统一诊断事件。

    参数:
        event（OperationLifecycleEvent）表示尚未信任的类型化生命周期事实。

    返回:
        DiagnosticEvent: 以 Span 作为本次操作关联标识、保留登记的生命周期元数据的诊断事件。

    异常:
        ValueError: 任一核心引用、状态关系或耗时不满足闭集时抛出。
    """

    validate_wire_safe_reference_text(event.span_id, "span_id")
    if event.parent_span_id is not None:
        validate_wire_safe_reference_text(event.parent_span_id, "parent_span_id")
    projected_fields, dropped_field_count = _project_operation_fields(event.fields)
    if event.status is OperationStatus.STARTED:
        for field_name in (
            "attempt_count",
            "event_count",
            "event_ref",
            "outcome_reason",
            "result_ref",
            "upstream_http_status",
            "upstream_reason",
        ):
            if field_name in projected_fields:
                projected_fields.pop(field_name)
                dropped_field_count += 1
    existing_dropped_count_value = projected_fields.pop("dropped_field_count", 0)
    existing_dropped_count = existing_dropped_count_value if type(existing_dropped_count_value) is int else 0
    total_dropped_count = min(
        MAX_HTTP_LOG_INTEGER,
        existing_dropped_count + dropped_field_count,
    )
    if total_dropped_count:
        projected_fields["dropped_field_count"] = total_dropped_count
    event_name = operation_event_name(event.operation_kind, event.status)
    context: dict[str, str | int | bool] = {
        **projected_fields,
        "span_id": event.span_id,
        "operation_kind": event.operation_kind.value,
    }
    if event.parent_span_id is not None:
        context["parent_span_id"] = event.parent_span_id
    if event.duration_ms is not None:
        if not is_safe_http_machine_value_v1("duration_ms", event.duration_ms):
            raise ValueError("duration_ms 必须是有界非负整数")
        context["duration_ms"] = event.duration_ms
    if event.failure_stage is not None:
        context["failure_stage"] = event.failure_stage.value
    for field_name, value in (
        ("failure_reason", event.failure_reason),
        ("error_code", event.error_code),
    ):
        if value is not None:
            if not is_safe_http_machine_value_v1(field_name, value):
                raise ValueError(f"{field_name} 不符合操作生命周期字段合同")
            context[field_name] = validate_wire_safe_reference_text(value, field_name)
    if not is_valid_operation_lifecycle_event(
        {**context, "event_name": event_name, "trace_id": event.trace_id, "status": event.status.value}
    ):
        raise ValueError("操作生命周期字段关系不完整或自相矛盾")
    return DiagnosticEvent(
        event_name=event_name,
        trace_id=event.trace_id,
        operation_id=event.span_id,
        status=event.status.value,
        context=context,
        exception=event.exception,
    )


class OperationObservation:
    """持有关联身份、耗时和唯一终态；可跨任务交接，不持有 ContextVar 令牌。"""

    def __init__(
        self,
        *,
        trace_id: str,
        operation_kind: OperationKind,
        parent_span_id: str | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """冻结关联身份和开始态字段；观测输入故障不会阻止业务进入上下文。

        参数:
            trace_id（str）表示当前请求、恢复任务或事务的安全关联标识。
            operation_kind（OperationKind）表示本次非 HTTP 操作类别。
            parent_span_id（str | None）表示显式父 Span；为空时继承最内层操作或入站 HTTP Span。
            fields（Mapping[str, str | int | None] | None）表示开始态与终态共享的安全引用和分类。
        """

        self.trace_id = trace_id
        self.operation_kind = operation_kind
        self.parent_span_id = get_current_parent_span_id() if parent_span_id is None else parent_span_id
        self.span_id = try_new_span_id()
        self._base_fields = _copy_fields_fail_open(fields)
        self._terminal_status: OperationStatus | None = None
        self._terminal_stage: HttpFailureStage | None = None
        self._terminal_reason: str | None = None
        self._terminal_error_code: str | None = None
        self._terminal_exception: BaseException | ExceptionDiagnostic | None = None
        self._terminal_fields: dict[str, str | int | None] = {}
        self._finished = False

        self._started_at_ns = try_monotonic_start_ns()
        if self.span_id is None:
            return
        emit_operation_lifecycle_event(
            OperationLifecycleEvent(
                trace_id=self.trace_id,
                span_id=self.span_id,
                parent_span_id=self.parent_span_id,
                operation_kind=self.operation_kind,
                status=OperationStatus.STARTED,
                fields=self._base_fields,
            )
        )

    def succeed(self, *, fields: Mapping[str, str | int | None] | None = None) -> None:
        """把正常完成登记为当前操作的唯一终态。

        参数:
            fields（Mapping[str, str | int | None] | None）表示终态附加的候选安全维度；``None`` 表示不追加，
                非登记字段和值会在事件投影时丢弃而不影响业务结果。
        """

        self._register_terminal(OperationStatus.SUCCESS, fields=fields)

    def complete(
        self,
        status: OperationStatus,
        *,
        failure_stage: HttpFailureStage | None = None,
        failure_reason: str | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """采用调用方已裁决的终态；状态与归因继续通过现有事件关系校验。

        用于内部结果跨层传递后的观测，不重新解释业务状态、摘要或异常文本。
        取消及实际异常仍由原上下文处理，不经本入口包装。
        """
        self._register_terminal(
            status,
            failure_stage=failure_stage,
            failure_reason=failure_reason,
            fields=fields,
        )

    def reject(
        self,
        *,
        failure_stage: HttpFailureStage,
        failure_reason: str,
        error_code: str | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """登记已处理且不应重试为内部故障的业务拒绝终态。

        参数:
            failure_stage（HttpFailureStage）表示作出拒绝裁决的受治理阶段，用于校验状态与归因关系。
            failure_reason（str）表示与拒绝阶段匹配的稳定闭集原因，不得包含任意异常或响应文本。
            error_code（str | None）表示可选的已治理公开错误码；``None`` 表示本次拒绝无公开错误码。
            fields（Mapping[str, str | int | None] | None）表示可选终态维度候选；只会保留登记过的安全
                引用、闭集分类与计数，``None`` 表示不追加。
        """

        self._register_terminal(
            OperationStatus.REJECTED,
            failure_stage=failure_stage,
            failure_reason=failure_reason,
            error_code=error_code,
            fields=fields,
        )

    def degrade(
        self,
        *,
        failure_stage: HttpFailureStage | None = None,
        failure_reason: str | None = None,
        exception: BaseException | ExceptionDiagnostic | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """登记业务完成但使用受控降级路径的唯一终态。

        参数:
            failure_stage（HttpFailureStage | None）表示触发降级的受治理阶段；无失败归因时为 ``None``。
            failure_reason（str | None）表示可选稳定降级原因；无失败归因时为 ``None``，不得传入原始错误文本。
            exception（BaseException | ExceptionDiagnostic | None）表示原异常或边界已冻结的异常位置；
                仅实际吞掉实现异常时提供，网络与业务降级为空。
            fields（Mapping[str, str | int | None] | None）表示可选终态维度候选；只会保留登记过的安全
                引用、闭集分类与计数，``None`` 表示不追加。
        """

        self._register_terminal(
            OperationStatus.DEGRADED,
            failure_stage=failure_stage,
            failure_reason=failure_reason,
            exception=exception,
            fields=fields,
        )

    def fail(
        self,
        *,
        failure_stage: HttpFailureStage,
        failure_reason: str,
        error_code: str | None = None,
        exception: BaseException | ExceptionDiagnostic | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """登记失败阶段、稳定原因和可选异常位置作为唯一终态。

        参数:
            failure_stage（HttpFailureStage）表示最终确认故障的受治理阶段，用于稳定归因。
            failure_reason（str）表示与失败阶段匹配的稳定闭集原因，不得包含上游响应或异常消息。
            error_code（str | None）表示可选的已治理公开错误码；``None`` 表示没有可公开错误码。
            exception（BaseException | ExceptionDiagnostic | None）表示可选故障对象或已冻结快照；
                保留限定类型与有界位置，不输出异常正文或局部变量，``None`` 表示没有证据。
            fields（Mapping[str, str | int | None] | None）表示可选终态维度候选；只会保留登记过的安全
                引用、闭集分类与计数，``None`` 表示不追加。
        """

        self._register_terminal(
            OperationStatus.FAILED,
            failure_stage=failure_stage,
            failure_reason=failure_reason,
            error_code=error_code,
            exception=exception,
            fields=fields,
        )

    def finish(self, exception: BaseException | None = None) -> None:
        """补齐异常或遗漏终态并发射一次；不绑定或恢复调用任务上下文。

        参数:
            exception（BaseException | None）表示未由业务分支消化的异常或取消；已有失败只补齐缺失证据。
                正常完成或已明确登记拒绝时传入 None，保留该分支的终态分类。
        """
        if self._finished:
            return
        if exception is not None:
            if self._terminal_status is not OperationStatus.FAILED:
                cancelled = isinstance(exception, asyncio.CancelledError)
                self._replace_terminal(
                    OperationStatus.FAILED,
                    failure_stage=(
                        HttpFailureStage.APPLICATION if cancelled else HttpFailureStage.UNHANDLED_EXCEPTION
                    ),
                    failure_reason="cancelled" if cancelled else "unexpected_exception",
                    exception=None if cancelled else exception,
                )
            elif (
                self._terminal_exception is None
                and not isinstance(exception, asyncio.CancelledError)
            ):
                # 单一字段承载原异常或冻结快照；退出时只补齐缺失证据。
                self._terminal_exception = exception
        elif self._terminal_status is None:
            self._replace_terminal(
                OperationStatus.FAILED,
                failure_stage=HttpFailureStage.APPLICATION,
                failure_reason="terminal_outcome_missing",
            )
        self._emit_terminal()

    def _register_terminal(
        self,
        status: OperationStatus,
        *,
        failure_stage: HttpFailureStage | None = None,
        failure_reason: str | None = None,
        error_code: str | None = None,
        exception: BaseException | ExceptionDiagnostic | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """只接受调用方登记的第一个终态，避免一次操作产生互相矛盾的完成事件。

        参数:
            status（OperationStatus）表示公开终态方法选定的成功、拒绝、降级或失败主分类。
            failure_stage（HttpFailureStage | None）表示可选失败归因阶段；成功或无归因降级为 ``None``。
            failure_reason（str | None）表示可选稳定闭集原因；不得携带任意异常或上游响应文本。
            error_code（str | None）表示可选的已治理公开错误码，缺少公开错误码时为 ``None``。
            exception（BaseException | ExceptionDiagnostic | None）表示可选故障对象或已冻结快照，
                供终态发射时形成有界异常位置。
            fields（Mapping[str, str | int | None] | None）表示终态附加维度候选；复制失败或为空时按无
                附加字段处理，最终只保留登记过的安全字段。
        """

        if self._finished or self._terminal_status is not None:
            return
        self._replace_terminal(
            status,
            failure_stage=failure_stage,
            failure_reason=failure_reason,
            error_code=error_code,
            exception=exception,
            fields=fields,
        )

    def _replace_terminal(
        self,
        status: OperationStatus,
        *,
        failure_stage: HttpFailureStage | None = None,
        failure_reason: str | None = None,
        error_code: str | None = None,
        exception: BaseException | ExceptionDiagnostic | None = None,
        fields: Mapping[str, str | int | None] | None = None,
    ) -> None:
        """设置唯一终态；仅供首次登记和异常覆盖先前非失败终态。

        参数:
            status（OperationStatus）表示要写入缓存的终态主分类；异常退出可用失败覆盖先前非失败分类。
            failure_stage（HttpFailureStage | None）表示与该终态关联的可选归因阶段。
            failure_reason（str | None）表示可选稳定闭集原因；原始异常消息不得存入此字段。
            error_code（str | None）表示可选的已治理公开错误码，未提供时清空旧值。
            exception（BaseException | ExceptionDiagnostic | None）表示可选故障对象或已冻结快照，
                发射时形成不含正文的异常位置。
            fields（Mapping[str, str | int | None] | None）表示替换终态时冻结的附加维度候选；``None``
                或复制故障会清空附加字段，字段白名单校验推迟到发射阶段。
        """

        self._terminal_status = status
        self._terminal_stage = failure_stage
        self._terminal_reason = failure_reason
        self._terminal_error_code = error_code
        self._terminal_exception = exception
        self._terminal_fields = _copy_fields_fail_open(fields)

    def _emit_terminal(self) -> None:
        """使用开始态 Span 和单调耗时尽力写出最终事实。"""

        if self._finished:
            return
        self._finished = True
        if self.span_id is None or self._terminal_status is None:
            return
        fields = dict(self._base_fields)
        fields.update(self._terminal_fields)
        emit_operation_lifecycle_event(
            OperationLifecycleEvent(
                trace_id=self.trace_id,
                span_id=self.span_id,
                parent_span_id=self.parent_span_id,
                operation_kind=self.operation_kind,
                status=self._terminal_status,
                duration_ms=try_monotonic_duration_ms(self._started_at_ns),
                failure_stage=self._terminal_stage,
                failure_reason=self._terminal_reason,
                error_code=self._terminal_error_code,
                exception=self._terminal_exception,
                fields=fields,
            )
        )


@contextmanager
def operation_context(observation: OperationObservation) -> Iterator[None]:
    """在原任务词法作用域中绑定 Span；令牌只由本次 with 创建并恢复。

    参数:
        observation（OperationObservation）表示已开始的操作身份；作用域退出不发射终态。

    返回:
        Iterator[None]: 为作用域内子调用提供父 Span，绑定或恢复失败只计入观测健康。
    """
    token: Token[str | None] | None = None
    if observation.span_id is not None:
        try:
            token = bind_current_operation_span_id(observation.span_id)
        except Exception:
            record_observability_result(ObservabilityEmitResult.CONTEXT_FAILURE)
    try:
        yield
    finally:
        if token is not None:
            try:
                reset_current_operation_span_id(token)
            except Exception:
                record_observability_result(ObservabilityEmitResult.CONTEXT_FAILURE)


@contextmanager
def observe_operation(
    *,
    trace_id: str,
    operation_kind: OperationKind,
    parent_span_id: str | None = None,
    fields: Mapping[str, str | int | None] | None = None,
) -> Iterator[OperationObservation]:
    """用单个 with 开始操作、绑定上下文并在退出时完成唯一终态。

    参数:
        trace_id（str）表示当前链路的安全关联标识。
        operation_kind（OperationKind）表示要观测的操作类别。
        parent_span_id（str | None）表示显式父 Span；为空时继承当前上下文。
        fields（Mapping[str, str | int | None] | None）表示开始与终态共享的安全维度。

    返回:
        Iterator[OperationObservation]: 供业务分支登记成功、拒绝、降级或失败的终态句柄。
    """
    observation = OperationObservation(
        trace_id=trace_id, operation_kind=operation_kind, parent_span_id=parent_span_id, fields=fields,
    )
    with operation_context(observation):
        try:
            yield observation
        except BaseException as exception:
            observation.finish(exception)
            raise
        else:
            observation.finish()


def _copy_fields_fail_open(
    fields: Mapping[str, str | int | None] | None,
) -> dict[str, str | int | None]:
    """尽力复制调用方字段；异常 Mapping 不得改变业务结果。

    参数:
        fields（Mapping[str, str | int | None] | None）表示尚未执行字段白名单投影的候选维度；``None``
            表示没有候选字段，读取键值时的任意异常按空集合处理。

    返回:
        dict[str, str | int | None]: 成功时返回与调用方容器分离的浅副本；输入为空或复制失败时返回空字典。
    """

    if fields is None:
        return {}
    try:
        return dict(fields)
    except Exception:
        record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
        return {}


def _project_operation_fields(
    fields: Mapping[str, str | int | None],
) -> tuple[dict[str, str | int], int]:
    """逐字段投影安全维度，并只统计而不回显被拒字段。

    参数:
        fields（Mapping[str, str | int | None]）表示尚未信任的可选字段集合。

    返回:
        tuple[dict[str, str | int], int]: 合法字段副本与被拒字段数量；单个字段非法不会丢弃事件。
    """

    projected: dict[str, str | int] = {}
    dropped_field_count = 0
    for key, value in fields.items():
        if value is None:
            continue
        if (key not in STRUCTURED_OBSERVATION_STRING_FIELDS and key not in STRUCTURED_OBSERVATION_INTEGER_FIELDS
                or not is_safe_http_machine_value_v1(key, value)):
            dropped_field_count += 1
            continue
        if isinstance(value, str):
            try:
                validate_wire_safe_reference_text(value, key)
            except ValueError:
                dropped_field_count += 1
                continue
        projected[key] = value
    return projected, dropped_field_count
