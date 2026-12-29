"""集中保存 HTTP 适配层跨中间件共享的类型化请求状态。

单一私有状态对象承载 Trace、操作候选、认证身份、错误契约、审计去重和失败证据；公开函数负责
读写这些事实，ASGI ``scope['state']`` 不直接暴露字段形态。
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from typing import Final

from starlette.types import Scope

from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.observability.diagnostics import ExceptionDiagnostic, project_exception_metadata_v1
from agent_contracts.observability.http import HttpFailureStage
from app.observability.tracing import create_trace_id

_HTTP_REQUEST_STATE_KEY: Final[str] = "http_request_state"


@dataclass(frozen=True, slots=True)
class HttpFailure:
    """保存生命周期终态所需的闭集失败分类与可选异常类型、代码位置。"""

    stage: HttpFailureStage
    reason: str | None = None
    exception: ExceptionDiagnostic | None = None


@dataclass(slots=True)
class _HttpRequestState:
    """保存一次请求中由多个 HTTP 边界共同消费的内部事实。"""

    trace_id: str | None = None
    failure: HttpFailure | None = None


def bind_request_trace_id(scope: Scope, trace_id: str) -> None:
    """把协议层已经验证的 Trace 绑定为当前请求的单一关联事实。

    参数:
        scope（Scope）表示当前 HTTP ASGI 上下文，内部私有状态只在该请求生命周期内有效。
        trace_id（str）表示路由前边界已选择，同时通过 wire 格式与无凭据语义校验的关联标识。

    相同值可幂等重复绑定；不同值会被拒绝，避免错误处理器或下游组件改写生命周期已经选择的 Trace。
    安全校验只允许该值传播和关联，不赋予调用者身份、授权或调用唯一性语义。
    """

    if not is_safe_trace_reference(trace_id):
        raise ValueError("trace_id 不符合关联标识格式契约")
    state = _request_state(scope)
    if state.trace_id is not None and state.trace_id != trace_id:
        raise ValueError("请求 trace_id 已经绑定且不得改写")
    state.trace_id = trace_id


def bound_request_trace_id(scope: Scope) -> str | None:
    """读取已经绑定且仍符合 wire 与无凭据语义契约的请求 Trace。

    参数:
        scope（Scope）表示可能已由生命周期层绑定 Trace 的当前 HTTP 上下文。

    返回:
        str | None: 私有状态中存在安全 Trace 时返回原值；状态缺失、格式非法或值呈现凭据形态时返回
        ``None``。
    """

    state = _existing_request_state(scope)
    if state is None or not is_safe_trace_reference(state.trace_id):
        return None
    return state.trace_id


def get_or_create_request_trace_id(scope: Scope) -> str:
    """读取当前请求绑定的 Trace，并在生命周期状态缺失时生成和持久化回退值。

    参数:
        scope（Scope）表示当前 HTTP 上下文；完整 ASGI 请求通常已经由生命周期层绑定 Trace。

    返回:
        str: 已绑定 Trace，或独立调用响应适配边界时生成并绑定的同一回退 Trace。
    """

    trace_id = bound_request_trace_id(scope)
    if trace_id is not None:
        return trace_id
    trace_id = create_trace_id()
    bind_request_trace_id(scope, trace_id)
    return trace_id


def set_http_failure(
    scope: Scope,
    failure_stage: HttpFailureStage,
    *,
    failure_reason: str | None = None,
    exception: BaseException | None = None,
    overwrite: bool = False,
) -> None:
    """保存终态归因；所有请求的异常统一投影为类型与有界代码位置。

    参数:
        scope（Scope）表示当前 HTTP ASGI 上下文。
        failure_stage（HttpFailureStage）表示生命周期终态的闭集归因阶段。
        failure_reason（str | None）表示可选稳定原因码；不得包含请求或异常原文。
        exception（BaseException | None）表示真实内部故障，只保留统一安全诊断元数据。
        overwrite（bool）表示是否强制用本次阶段、原因和异常证据替换已有值；仅最终写出或传输边界
            已确认原分类不再表达实际终态根因时使用。
    """

    if not isinstance(failure_stage, HttpFailureStage):
        raise TypeError("failure_stage 必须是 HttpFailureStage")
    state = _request_state(scope)
    current = state.failure
    stage = failure_stage if overwrite or current is None else current.stage
    reason = (
        failure_reason
        if failure_reason is not None and (overwrite or current is None or current.reason is None)
        else None
        if current is None
        else current.reason
    )
    evidence = None if current is None else current.exception
    if exception is not None and (overwrite or evidence is None):
        with suppress(Exception):
            evidence = project_exception_metadata_v1(exception)
    state.failure = HttpFailure(stage=stage, reason=reason, exception=evidence)


def http_failure(scope: Scope) -> HttpFailure | None:
    """读取生命周期边界已经确认的失败事实。

    参数:
        scope（Scope）表示多个 HTTP 边界共享失败分类的当前请求上下文。

    返回:
        HttpFailure | None: 已有边界确认失败时返回首次阶段、稳定原因及可选异常类型、代码位置；否则为空。
    """

    state = _existing_request_state(scope)
    return None if state is None else state.failure


def _request_state(scope: Scope) -> _HttpRequestState:
    """取得可写请求状态，并把非法上游 ``state`` 收口为新的局部字典。

    参数:
        scope（Scope）表示需要读取或写入内部 HTTP 事实的当前 ASGI 上下文。

    返回:
        _HttpRequestState: 当前请求唯一私有状态对象；首次访问或上游 state 形态非法时创建新对象。
    """

    raw_state = scope.get("state")
    if not isinstance(raw_state, dict):
        raw_state = {}
        scope["state"] = raw_state
    request_state = raw_state.get(_HTTP_REQUEST_STATE_KEY)
    if not isinstance(request_state, _HttpRequestState):
        request_state = _HttpRequestState()
        raw_state[_HTTP_REQUEST_STATE_KEY] = request_state
    return request_state


def _existing_request_state(scope: Scope) -> _HttpRequestState | None:
    """只读取得请求状态；缺失或遭破坏时不制造新的认证或错误事实。

    参数:
        scope（Scope）表示只允许读取既有内部事实的当前 ASGI 上下文。

    返回:
        _HttpRequestState | None: 私有状态对象存在且类型正确时返回；未初始化或 state 形态非法时为空。
    """

    raw_state = scope.get("state")
    if not isinstance(raw_state, dict):
        return None
    request_state = raw_state.get(_HTTP_REQUEST_STATE_KEY)
    return request_state if isinstance(request_state, _HttpRequestState) else None
