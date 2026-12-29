"""已准备模型 provider 的运行包装、硬 deadline、取消与资源关闭边界。

本模块只消费 Prepared plan；它不选择注册项、不解释原始 Settings，也不导入具体 provider 实现。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Coroutine
from contextlib import suppress
from functools import partial
from typing import Any, Final, Protocol, runtime_checkable

from agent_contracts.foundation.exceptions import (
    BoundaryControlFlowGroup,
    await_boundary_operation,
    consume_detached_task_result,
    create_boundary_task,
    exception_diagnostic_from_exception,
    preserve_boundary_control_flow,
    publish_condition_terminal_state,
    task_needs_observation,
)
from agent_contracts.observability.diagnostics import (
    DiagnosticEmitter,
    DiagnosticEvent,
    DiagnosticEventName,
    ExceptionDiagnostic,
    project_diagnostic_metadata_v1,
    project_exception_metadata_v1,
)
from agent_contracts.runtime.execution_budget import ExecutionBudgetExhausted, remaining_execution_seconds
from agent_contracts.runtime.model import (
    MODEL_PROVIDER_IMPLEMENTATION_FAILURE_REASONS,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.model_configuration import ModelGeneration
from agent_contracts.runtime.model_output import ModelContentReceiverError
from agent_contracts.runtime.native_model import ModelRequest
from agent_runtime.errors import ModelNotDispatched
from model_gateway.admission import register_model_resource_call, require_model_resource_permit
from model_gateway.lifecycle import emit_model_lifecycle_failure
from model_gateway.providers.contracts import NativeModelInputValidator, bind_generation_profile
from model_gateway.providers.planning import PreparedModelProviderPlan

_MODEL_PROVIDER_HARD_DEADLINE_REASONS: Final[frozenset[str]] = frozenset(
    {
        "MODEL_PROVIDER_START_TIMEOUT",
        "MODEL_PROVIDER_CLOSE_TIMEOUT",
    }
)


class _HardDeadlineExceeded(RuntimeError):
    """标记注册包装器触发的稳定硬 deadline，不混淆 provider 自身 RuntimeError。"""

    def __init__(self, reason: str) -> None:
        """只接受包装器登记的启动或关闭超时原因；其他文本抛出 ValueError。"""

        if reason not in _MODEL_PROVIDER_HARD_DEADLINE_REASONS:
            raise ValueError("模型 provider hard deadline 原因未登记")
        super().__init__(reason)


class _ModelProviderImplementationError(RuntimeError):
    """标记具体 provider 在 factory、启动或执行阶段产生的稳定外层失败。"""


@runtime_checkable
class _AsyncProviderClosePort(Protocol):
    """工厂返回值即使形状不完整也可用于补偿清理的最小端口。"""

    async def aclose(self) -> None:
        """关闭工厂已经取得的实现资源。"""


@runtime_checkable
class _UntrustedModelProviderPort(_AsyncProviderClosePort, Protocol):
    """工厂结果在响应合同复核前提供的最小异步调用形状。"""

    async def astart(self) -> None:
        """启动实现资源。"""

    async def generate(self, request: ModelProviderRequest) -> object:
        """返回实现产生的未信任结果；包装器另核结果形状、adapter 引用与两级请求身份。"""


def _async_provider_close(candidate: object) -> Callable[[], Coroutine[Any, Any, None]] | None:
    """冻结候选对象的异步关闭方法，供后续准备失败时补偿；缺少真实异步方法时返回空。"""

    if isinstance(candidate, _AsyncProviderClosePort):
        close = candidate.aclose
        if inspect.iscoroutinefunction(close):
            return close
    return None


def _model_provider_port(candidate: object) -> _UntrustedModelProviderPort | None:
    """仅在启动、生成和关闭均为异步方法时返回收窄端口，否则返回空。"""

    if not isinstance(candidate, _UntrustedModelProviderPort):
        return None
    if not all(
        inspect.iscoroutinefunction(method) for method in (candidate.astart, candidate.generate, candidate.aclose)
    ):
        return None
    return candidate


def _model_provider_response_contract(
    response: object | None,
    *,
    adapter_ref: str,
    request: ModelProviderRequest,
) -> ModelProviderResponse | ModelProviderFailure:
    """核对未信任响应的类型、adapter 引用和两级请求身份。

    空值或合同不符时返回稳定失败；实现自报的失败原因只接受登记闭集，重建为一次尝试并移除其异常证据。
    不向调用方交付任意实现对象或原始异常文本。
    """

    if isinstance(response, ModelProviderFailure):
        # 失败 DTO 属于未信任实现返回值；异常证据只能由本包装器捕获真实异常时生成，不能接受
        # provider 自报的来源声明。包装器、Gateway 拥有的原因也不得由实现伪造；具体实现已经执行，
        # 因而任何被接受的实现原因都必须重建为恰好一次尝试。
        if (
            response.reason not in MODEL_PROVIDER_IMPLEMENTATION_FAILURE_REASONS
            or response.request_hash != request.request_hash
            or response.provider_input_hash != request.provider_input_hash
        ):
            return _response_contract_failure(request)
        return ModelProviderFailure(
            response.reason,
            request_hash=response.request_hash,
            provider_input_hash=response.provider_input_hash,
            upstream_reason=response.upstream_reason,
            upstream_http_status=response.upstream_http_status,
            attempt_count=1,
            input_capacity=response.input_capacity,
            response_issue=response.response_issue,
            response_usage=response.response_usage,
        )
    if not isinstance(response, ModelProviderResponse):
        return _response_contract_failure(request)
    if response.adapter_ref != adapter_ref:
        return _response_contract_failure(request)
    if response.request_hash != request.request_hash:
        return _response_contract_failure(request)
    if response.provider_input_hash != request.provider_input_hash:
        return _response_contract_failure(request)
    return response


def _response_contract_failure(request: ModelProviderRequest) -> ModelProviderFailure:
    """用可信请求身份构造未信任 provider 结果的统一合同失败。"""

    return ModelProviderFailure(
        ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID,
        request_hash=request.request_hash,
        provider_input_hash=request.provider_input_hash,
    )


def _preserved_control_flow_failure(error: BaseException) -> BaseException | None:
    """提取异常中的受保护控制流；无叶子时返回空，单叶子保留原对象。

    多个叶子用固定中立组名重新聚合，不传播第三方异常组的原始消息。
    """

    return preserve_boundary_control_flow(
        error,
        group=BoundaryControlFlowGroup.MODEL_PROVIDER,
    )


def _create_admitted_provider_task[T](operation: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """核验继承的资源许可，创建受控制流保护的业务子任务，并同步登记其资源占用。"""
    try:
        require_model_resource_permit()
    except BaseException:
        operation.close()
        raise
    task = create_boundary_task(operation)
    register_model_resource_call(task)
    return task


def _provider_close_failure(
    reason: str,
    source_exception: BaseException | None = None,
) -> RuntimeError:
    """以稳定关闭原因构造 RuntimeError；有源异常时将其及 traceback 保留在 cause 中。"""

    failure = RuntimeError(reason)
    if source_exception is not None:
        failure.__cause__ = source_exception
    return failure


def _provider_implementation_failure(
    reason: str,
    source_exception: BaseException,
) -> _ModelProviderImplementationError:
    """用固定原因包装工厂、启动或调用失败，原异常及 traceback 只保留在 cause 中。"""

    failure = _ModelProviderImplementationError(reason)
    failure.__cause__ = source_exception
    return failure


def _combine_provider_control_failures(failures: list[BaseException]) -> BaseException | None:
    """合并迟到生命周期的控制流叶子，供显式关闭时传播。"""

    if not failures:
        return None
    if len(failures) == 1:
        return failures[0]
    return BaseExceptionGroup("MODEL_PROVIDER_DEFERRED_CONTROL_FLOW", failures)


def _combine_provider_deferred_failures(failures: list[BaseException]) -> BaseException | None:
    """合并迟到启动与关闭的普通失败，保留固定摘要及各自的 cause。"""

    if not failures:
        return None
    if len(failures) == 1:
        return failures[0]
    return BaseExceptionGroup("模型 provider 延迟生命周期失败", failures)


class _RegisteredModelProvider:
    """从已准备计划创建模型端口，管理注册身份、调用及资源所有权。

    astart 创建并启动具体实现；调用核对 compiled 配置与两级请求身份。关闭先阻断新调用，
    再等待在途调用结束并释放实现；超出等待预算的调用及清理仍由延迟任务持有。
    本类型不重读环境或原始配置、不解释协议字段、不执行材料裁决，也不在失败时切换提供方。
    """

    def __init__(
        self,
        plan: PreparedModelProviderPlan,
        diagnostic_emitter: DiagnosticEmitter | None,
    ) -> None:
        """保存已启用的准备计划；缺少注册项、编译 profile 或合同即抛出 ValueError。

        构造期不调用工厂或创建客户端资源，具体实现由 astart 创建。
        """

        if plan.registration is None or plan.compiled_profile is None or plan.compiled_contract is None:
            raise ValueError("禁用 provider 计划不得构造运行端口")
        self._adapter_ref = plan.registration.provider_ref
        self._diagnostic_emitter = diagnostic_emitter
        self._factory = plan.registration.factory
        self._profile = plan.compiled_profile
        self._contract = plan.compiled_contract
        # 生成预算不扩展连接池启动、关闭与迟到调用回收的生命周期等待。
        self._lifecycle_timeout_seconds = min(plan.compiled_contract.timeout_seconds, 30.0)
        self._provider: _UntrustedModelProviderPort | None = None
        self._close_pending: Callable[[], Coroutine[Any, Any, None]] | None = None
        self._lifecycle_condition = asyncio.Condition()
        self._state = "new"
        self._active_calls: set[asyncio.Task[object]] = set()
        self._isolated_calls: set[asyncio.Task[object]] = set()
        self._deferred_cleanup_task: asyncio.Task[None] | None = None
        self._deferred_cleanup_factory: Callable[[], Coroutine[Any, Any, None]] | None = None
        self._deferred_close_task: asyncio.Task[Any] | None = None
        self._deferred_cleanup_failure: BaseException | None = None
        self._deferred_cleanup_control_failure: BaseException | None = None
        self._deferred_cleanup_timeout_reason: str | None = None

    @property
    def has_deferred_cleanup(self) -> bool:
        """公开未调度关闭、未完成清理或延迟失败，已执行的关闭不会因观察再次释放。"""
        return (
            self._close_pending is not None or self._deferred_cleanup_factory is not None
            or task_needs_observation(self._deferred_cleanup_task)
            or task_needs_observation(self._deferred_close_task, cancelled_is_failure=False)
            or self._deferred_cleanup_failure is not None or self._deferred_cleanup_control_failure is not None
        )

    async def astart(self) -> None:
        """在入口开放前创建、验证并启动异步端口；已启动时重复调用不再执行。

        关闭状态、工厂或启动失败抛出固定原因；端口形状不符抛出 ValueError。
        普通启动与清理失败同时发生时聚合中立错误；调用方取消、键盘中断和进程退出保持控制流语义。
        """

        async with self._lifecycle_condition:
            if self._state == "closed":
                raise RuntimeError("模型 provider 已关闭")
            if self._state == "started":
                return
            if self._state != "new":
                raise RuntimeError("模型 provider 生命周期状态非法")
            self._state = "starting"
            provider_result: object | None = None
            factory_failure: BaseException | None = None
            try:
                provider_result = self._factory(self._profile)
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                self._state = "closed"
                factory_failure = exc
            except BaseException as exc:
                self._state = "closed"
                factory_failure = _preserved_control_flow_failure(exc)
                if factory_failure is None:
                    factory_failure = _provider_implementation_failure("MODEL_PROVIDER_FACTORY_FAILED", exc)
                else:
                    emit_model_lifecycle_failure(self._diagnostic_emitter, exc)
            if factory_failure is not None:
                # 在 except 作用域外抛出，避免普通实现异常成为隐式 __context__。
                raise factory_failure
            if provider_result is None:
                self._state = "closed"
                raise ValueError("模型提供方工厂未返回异步 ModelProviderPort")

            provider: _UntrustedModelProviderPort | None = None
            start: Callable[[], Coroutine[Any, Any, None]] | None = None
            close: Callable[[], Coroutine[Any, Any, None]] | None = None
            preparation_failure: BaseException | None = None
            try:
                # 工厂交付后先持有关闭方法；属性检查和诊断绑定都是仍可能失败的准备动作。
                close = _async_provider_close(provider_result)
                provider = _model_provider_port(provider_result)
                if provider is not None:
                    start = provider.astart
                    if self._diagnostic_emitter is not None:
                        bind = getattr(provider, "bind_diagnostic_emitter", None)
                        if callable(bind):
                            bind(self._diagnostic_emitter)
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                preparation_failure = exc
            except BaseException as exc:
                preparation_failure = exc
                if _preserved_control_flow_failure(exc) is None:
                    preparation_failure = _provider_implementation_failure("MODEL_PROVIDER_FACTORY_RESULT_INVALID", exc)
            if preparation_failure is not None or provider is None or start is None or close is None:
                self._state = "closed"
                failure = preparation_failure
                if failure is None:
                    failure = ValueError("模型提供方工厂未返回异步 ModelProviderPort")
                if close is not None:
                    failure = await self._close_after_failed_start(
                        close,
                        primary_failure=failure,
                        group_message="模型 provider 启动校验与清理同时失败",
                        isolated_task_callback=self._register_deferred_close_task,
                    )
                else:
                    control_failure = _preserved_control_flow_failure(failure)
                    if control_failure is not None:
                        emit_model_lifecycle_failure(self._diagnostic_emitter, failure)
                        failure = control_failure
                raise failure
            primary_cleanup_done = asyncio.Event()
            primary_cleanup_tasks: list[asyncio.Task[Any]] = []

            def register_late_start(start_task: asyncio.Task[Any]) -> None:
                """把启动等待失败后仍存活的任务交给唯一补偿清理，保持首次关闭与补偿的顺序。"""

                self._register_late_start_cleanup(
                    start_task,
                    close=close,
                    primary_cleanup_done=primary_cleanup_done,
                    primary_cleanup_tasks=primary_cleanup_tasks,
                )

            start_failure: BaseException | None = None
            try:
                await await_boundary_operation(
                    start(),
                    timeout_error=_HardDeadlineExceeded,
                    timeout_seconds=self._lifecycle_timeout_seconds,
                    timeout_reason="MODEL_PROVIDER_START_TIMEOUT",
                    isolated_task_callback=register_late_start,
                )
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                start_failure = exc
            except _HardDeadlineExceeded as exc:
                start_failure = exc
            except BaseException as exc:
                start_failure = exc
                if _preserved_control_flow_failure(exc) is None:
                    start_failure = _provider_implementation_failure("MODEL_PROVIDER_START_FAILED", exc)
            if start_failure is not None:
                self._state = "closed"
                try:
                    startup_failure = await self._close_after_failed_start(
                        close,
                        primary_failure=start_failure,
                        group_message="模型 provider 启动与清理同时失败",
                        isolated_task_callback=(
                            self._register_deferred_close_task
                            if self._deferred_cleanup_task is None and self._deferred_cleanup_factory is None
                            else primary_cleanup_tasks.append
                        ),
                    )
                finally:
                    # 迟到启动必须等首次关闭真实结束后再执行补偿关闭，避免并发操作同一实现。
                    primary_cleanup_done.set()
                raise startup_failure
            primary_cleanup_done.set()
            self._provider = provider
            self._state = "started"

    async def _close_provider(
        self,
        close: Callable[[], Coroutine[Any, Any, None]],
        *,
        isolated_task_callback: Callable[[asyncio.Task[Any]], None] | None = None,
    ) -> None:
        """有界关闭已取得的实现；任务创建失败保留关闭方法，超时任务交给延迟观察或启动补偿。"""
        try:
            close_task = create_boundary_task(close())
        except BaseException:
            if self._deferred_cleanup_task is None and self._deferred_cleanup_factory is None:
                self._close_pending = close
            raise
        self._close_pending = None
        await await_boundary_operation(
            close_task,
            timeout_error=_HardDeadlineExceeded,
            timeout_seconds=self._lifecycle_timeout_seconds,
            timeout_reason="MODEL_PROVIDER_CLOSE_TIMEOUT",
            isolated_task_callback=isolated_task_callback or self._register_deferred_close_task,
        )

    async def _close_after_failed_start(
        self,
        close: Callable[[], Coroutine[Any, Any, None]],
        *,
        primary_failure: BaseException,
        group_message: str,
        isolated_task_callback: Callable[[asyncio.Task[Any]], None] | None = None,
    ) -> BaseException:
        """有界关闭启动或校验失败的实现，返回应由调用方抛出的脱敏失败。

        ``close`` 是取得实现后冻结的合法关闭方法，不要求实现已通过完整端口校验。
        ``primary_failure`` 若包含控制流，可保留准备或启动的原混合组；补偿后只交付选定控制流，
        不传播原组。
        普通主失败与关闭失败使用 ``group_message`` 聚合并保留各自 cause；取消与进程退出优先返回，
        被替代的普通失败仅记录安全定位信息。
        迟到启动通过回调持有首次关闭任务，补偿关闭须等待其真实结束。
        """
        close_failure: BaseException | None = None
        close_source: BaseException | None = None
        control_failure: BaseException | None = None
        try:
            await self._close_provider(close, isolated_task_callback=isolated_task_callback)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
            control_failure = exc
        except _HardDeadlineExceeded as exc:
            close_source = exc
            close_failure = _provider_close_failure(str(exc), exc)
        except BaseException as exc:
            close_source = exc
            control_failure = _preserved_control_flow_failure(exc)
            if control_failure is None:
                close_failure = _provider_close_failure("MODEL_PROVIDER_CLOSE_FAILED", exc)
        if control_failure is None:
            control_failure = _preserved_control_flow_failure(primary_failure)
        if control_failure is not None:
            emit_model_lifecycle_failure(self._diagnostic_emitter, primary_failure, close_source)
            return control_failure
        if close_failure is None:
            return primary_failure
        return BaseExceptionGroup(group_message, [primary_failure, close_failure])

    def _register_late_start_cleanup(
        self,
        start_task: asyncio.Task[Any],
        *,
        close: Callable[[], Coroutine[Any, Any, None]],
        primary_cleanup_done: asyncio.Event,
        primary_cleanup_tasks: list[asyncio.Task[Any]],
    ) -> None:
        """登记唯一迟到启动及其补偿关闭，不将迟到结果发布为可用端口。

        primary_cleanup_done 只表示首次有界关闭尝试已结束；存活任务由 primary_cleanup_tasks
        持有，补偿须等它们真实结束后再关闭同一实现。单次 new → starting 转换只登记一个迟到启动。
        """

        if (self._deferred_cleanup_task is not None or self._deferred_cleanup_factory is not None
                or self._deferred_close_task is not None):
            raise RuntimeError("MODEL_PROVIDER_LATE_START_OWNERSHIP_CONFLICT")
        self._deferred_cleanup_factory = partial(
            self._compensate_late_start, start_task, close=close,
            primary_cleanup_done=primary_cleanup_done, primary_cleanup_tasks=primary_cleanup_tasks,
        )
        self._deferred_cleanup_timeout_reason = "MODEL_PROVIDER_LATE_START_CLEANUP_TIMEOUT"
        self._start_deferred_cleanup()

    async def _compensate_late_start(
        self,
        start_task: asyncio.Task[Any],
        *,
        close: Callable[[], Coroutine[Any, Any, None]],
        primary_cleanup_done: asyncio.Event,
        primary_cleanup_tasks: list[asyncio.Task[Any]],
    ) -> None:
        """等待迟到启动、首次关闭尝试及其存活任务结束，再补偿关闭同一实现。

        启动无论成功、失败或产生控制流，均不发布端口，随后仍尝试补偿关闭。
        普通失败保留固定原因与源异常 cause；控制流缓存到 runtime，由后续显式关闭恢复。
        控制流优先时，普通失败只由此任务记录一次安全定位。
        """

        deferred_failures: list[BaseException] = []
        deferred_control_failures: list[BaseException] = []
        sources: list[BaseException] = []
        try:
            await start_task
        except BaseException as exc:
            sources.append(exc)
            control_failure = _preserved_control_flow_failure(exc)
            if control_failure is None:
                deferred_failures.append(_provider_implementation_failure("MODEL_PROVIDER_LATE_START_FAILED", exc))
            else:
                deferred_control_failures.append(control_failure)
        await primary_cleanup_done.wait()
        for cleanup_task in tuple(primary_cleanup_tasks):
            try:
                await cleanup_task
            except BaseException as exc:
                sources.append(exc)
                control_failure = _preserved_control_flow_failure(exc)
                if control_failure is None:
                    deferred_failures.append(_provider_close_failure("MODEL_PROVIDER_PRIMARY_CLOSE_LATE_FAILED", exc))
                else:
                    deferred_control_failures.append(control_failure)
        try:
            await close()
        except BaseException as exc:
            sources.append(exc)
            control_failure = _preserved_control_flow_failure(exc)
            if control_failure is None:
                deferred_failures.append(_provider_close_failure("MODEL_PROVIDER_LATE_START_CLEANUP_FAILED", exc))
            else:
                deferred_control_failures.append(control_failure)
        self._deferred_cleanup_control_failure = _combine_provider_control_failures(deferred_control_failures)
        if self._deferred_cleanup_control_failure is not None:
            emit_model_lifecycle_failure(self._diagnostic_emitter, *sources)
        else:
            self._deferred_cleanup_failure = _combine_provider_deferred_failures(deferred_failures)

    def _register_active_call_cleanup(
        self,
        active_calls: set[asyncio.Task[object]],
        provider: _UntrustedModelProviderPort,
    ) -> None:
        """接管关闭等待后或外层取消时的剩余调用，等其真实结束后再关闭同一 provider。

        延迟清理持有实现的最后引用，保证具体关闭不与生成调用并发。
        """

        if (self._deferred_cleanup_task is not None or self._deferred_cleanup_factory is not None
                or self._deferred_close_task is not None):
            raise RuntimeError("MODEL_PROVIDER_DEFERRED_CLEANUP_OWNERSHIP_CONFLICT")
        self._deferred_cleanup_factory = partial(self._close_after_active_calls, frozenset(active_calls), provider)
        self._deferred_cleanup_timeout_reason = "MODEL_PROVIDER_ACTIVE_CALL_CLEANUP_TIMEOUT"
        self._start_deferred_cleanup()

    def _register_deferred_close_task(self, close_task: asyncio.Task[Any]) -> None:
        """持有关闭等待失败后尚未实际结束的唯一实现关闭任务。

        此任务与迟到启动或在途调用清理互斥，由后续显式 aclose 有界观察终态。
        任务最终取消只作终态消费，不重复报告关闭边界已触发的取消。
        """

        if self._deferred_cleanup_task is not None or self._deferred_cleanup_factory is not None:
            raise RuntimeError("MODEL_PROVIDER_CLOSE_OWNERSHIP_CONFLICT")
        existing = self._deferred_close_task
        if existing is not None:
            if existing is not close_task:
                raise RuntimeError("MODEL_PROVIDER_CLOSE_OWNERSHIP_CONFLICT")
            return
        self._deferred_close_task = close_task
        close_task.add_done_callback(self._observe_lifecycle_task)

    def _observe_lifecycle_task(self, completed: asyncio.Task[Any]) -> None:
        """仅在唯一完成回调中交付意外混合失败；重复显式观察只恢复控制流。"""
        with suppress(BaseException):
            if completed.cancelled():
                return
            failure = completed.exception()
            if failure is not None and _preserved_control_flow_failure(failure) is not None:
                emit_model_lifecycle_failure(self._diagnostic_emitter, failure)

    async def _close_after_active_calls(
        self,
        active_calls: frozenset[asyncio.Task[object]],
        provider: _UntrustedModelProviderPort,
    ) -> None:
        """等待已接管的非协作调用真实退出，消费其异常，再串行关闭同一 provider。

        普通关闭失败保留固定原因与源异常 cause；取消、键盘中断及进程退出缓存在 runtime，
        交显式关闭恢复，不从无人等待的后台任务逸出。
        """

        for call_task in active_calls:
            with suppress(BaseException):
                await call_task
        try:
            await provider.aclose()
        except BaseException as exc:
            self._deferred_cleanup_control_failure = _preserved_control_flow_failure(exc)
            if self._deferred_cleanup_control_failure is not None:
                emit_model_lifecycle_failure(self._diagnostic_emitter, exc)
            else:
                self._deferred_cleanup_failure = _provider_close_failure("MODEL_PROVIDER_DEFERRED_CLOSE_FAILED", exc)

    def _start_deferred_cleanup(self) -> None:
        """把已持有的补偿事实交给任务；创建失败时保留事实，后续显式关闭重试。"""
        factory = self._deferred_cleanup_factory
        if factory is None:
            return
        cleanup_task = create_boundary_task(factory())
        self._deferred_cleanup_task = cleanup_task
        self._deferred_cleanup_factory = None
        cleanup_task.add_done_callback(self._observe_lifecycle_task)

    async def _wait_for_deferred_cleanup(self) -> BaseException | None:
        """在生命周期预算内观察唯一延迟清理，并在显式关闭中恢复缓存的控制流。

        尚未调度时重试创建；创建失败保留待办，普通失败返回固定原因，控制流继续传播。
        清理成功返回空，失败返回已记录原因，尚未结束返回固定超时。每次等待不超过 30 秒，
        观察超时不会取消 runtime 仍持有的任务。
        """

        scheduling_failure: BaseException | None = None
        try:
            self._start_deferred_cleanup()
        except BaseException as error:
            scheduling_failure = error
        if scheduling_failure is not None:
            control_failure = _preserved_control_flow_failure(scheduling_failure)
            if control_failure is not None:
                emit_model_lifecycle_failure(self._diagnostic_emitter, scheduling_failure)
                raise control_failure from None
            return _provider_close_failure("MODEL_PROVIDER_LATE_START_CLEANUP_FAILED", scheduling_failure)
        cleanup_task = self._deferred_cleanup_task
        if cleanup_task is None:
            return self._deferred_cleanup_failure
        done, _pending = await asyncio.wait((cleanup_task,), timeout=self._lifecycle_timeout_seconds)
        if cleanup_task not in done:
            timeout_reason = self._deferred_cleanup_timeout_reason
            if timeout_reason is None:
                return _provider_close_failure("MODEL_PROVIDER_DEFERRED_CLEANUP_STATE_INVALID")
            return _provider_close_failure(timeout_reason)
        if self._deferred_cleanup_control_failure is not None:
            raise self._deferred_cleanup_control_failure
        try:
            task_failure = cleanup_task.exception()
        except asyncio.CancelledError as exc:
            task_failure = exc
        if task_failure is not None:
            control_failure = _preserved_control_flow_failure(task_failure)
            if control_failure is not None:
                raise control_failure
            return _provider_close_failure("MODEL_PROVIDER_LATE_START_CLEANUP_FAILED", task_failure)
        return self._deferred_cleanup_failure

    async def _wait_for_deferred_close(self) -> RuntimeError | None:
        """有界观察迟到关闭，消费最终取消并返回固定普通失败；无任务或成功时返回空。

        返回值只表示可报告的失败，不证明底层资源已释放。实现的键盘中断、进程退出和混合控制流
        由显式关闭恢复；观察者被取消时继续传播，底层任务仍运行。
        每次等待不超过 30 秒，超时不取消底层任务，也不再次调用 provider.aclose。
        """

        close_task = self._deferred_close_task
        if close_task is None:
            return None
        done, _pending = await asyncio.wait((close_task,), timeout=self._lifecycle_timeout_seconds)
        if close_task not in done:
            return _provider_close_failure("MODEL_PROVIDER_CLOSE_CLEANUP_TIMEOUT")
        try:
            task_failure = close_task.exception()
        except asyncio.CancelledError:
            # 关闭边界已报告超时或取消；最终取消只作终态消费。
            return None
        if task_failure is None:
            return None
        control_failure = _preserved_control_flow_failure(task_failure)
        if control_failure is not None:
            raise control_failure
        return _provider_close_failure("MODEL_PROVIDER_DEFERRED_CLOSE_FAILED", task_failure)

    def validate_native_request(self, request: ModelRequest, *, temperature: float,
                                generation: ModelGeneration | None = None) -> None:
        """沿注册边界执行纯协议容量检查；已知零派发拒绝不能写入未知外呼账本。"""
        if self._state != "started" or self._provider is None:
            raise ModelNotDispatched("native_provider_not_started")
        if self._isolated_calls and any(not task.done() for task in self._isolated_calls):
            raise ModelNotDispatched("native_provider_isolated")
        if not isinstance(self._provider, NativeModelInputValidator):
            raise ModelNotDispatched("native_input_validation_unavailable")
        if generation is None:
            self._provider.validate_native_request(request, temperature=temperature)
        else:
            bind_generation_profile(self._profile, generation)
            self._provider.validate_native_request(request, temperature=temperature, generation=generation)

    async def generate(
        self,
        request: ModelProviderRequest,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """调用已启动的实现，核对配置与结果的注册身份。

        默认使用准备计划合同；携带 generation 时先在同一服务绑定内派生调用配置，再核对
        model_config_ref 和 temperature。引用或温度不符、实现尚未启动时抛出 RuntimeError。
        成功响应须匹配 adapter_ref、request_hash 和 provider_input_hash；超时、普通实现异常、
        迟到调用隔离和结果合同错误返回安全失败 DTO，原异常只供脱敏后的内部诊断。
        正文接收失败、原执行预算耗尽和受保护控制流在记录终态后继续传播，不重新发放预算。
        实现吞掉取消时，在迟到任务真正退出前拒绝新调用，避免后台任务无界累积。
        """

        try:
            profile = (self._contract if request.generation is None
                       else bind_generation_profile(self._profile, request.generation))
            if request.model_config_ref != profile.model_config_ref or request.temperature != profile.temperature:
                raise RuntimeError("模型提供方请求配置与当前 prepared plan 不一致")
        except BaseException as exc:
            self._emit_provider_request(request, status="rejected")
            self._emit_provider_terminal_exception(
                request,
                exc,
                failure_stage="request_contract",
            )
            raise
        # 合同合法即声明 started；生命周期锁等待也是实际调用链的一部分，取消或控制流故障必须闭合终态。
        self._emit_provider_request(request, status="started")
        try:
            await self._lifecycle_condition.acquire()
        except BaseException as exc:
            self._emit_provider_terminal_exception(
                request,
                exc,
                failure_stage="lifecycle_lock",
            )
            raise
        try:
            if self._state != "started" or self._provider is None:
                exception = RuntimeError("模型 provider runtime 未启动")
                self._emit_provider_terminal_exception(
                    request,
                    exception,
                    failure_stage="runtime_state",
                )
                raise exception
            self._isolated_calls.difference_update(tuple(task for task in self._isolated_calls if task.done()))
            if self._isolated_calls:
                return self._emit_provider_result(
                    request,
                    ModelProviderFailure(
                        ModelProviderFailureReason.CALL_ISOLATED,
                        request_hash=request.request_hash,
                        provider_input_hash=request.provider_input_hash,
                        attempt_count=0,
                    ),
                )
            provider = self._provider
            setup_control_failure: BaseException | None = None
            try:
                loop = asyncio.get_running_loop()
                call_deadline = loop.time() + remaining_execution_seconds(profile.timeout_seconds)
                call_task = _create_admitted_provider_task(provider.generate(request))
            except (ExecutionBudgetExhausted, asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                self._emit_provider_terminal_exception(
                    request,
                    exc,
                    failure_stage="call_setup",
                )
                raise
            except BaseException as exc:
                setup_control_failure = _preserved_control_flow_failure(exc)
                if setup_control_failure is None:
                    return self._emit_provider_result(
                        request,
                        ModelProviderFailure(
                            ModelProviderFailureReason.CALL_SETUP_FAILED,
                            request_hash=request.request_hash,
                            provider_input_hash=request.provider_input_hash,
                            attempt_count=0,
                        ),
                        exception=exc,
                    )
            if setup_control_failure is not None:
                self._emit_provider_terminal_exception(
                    request,
                    setup_control_failure,
                    failure_stage="call_setup",
                )
                raise setup_control_failure
            self._active_calls.add(call_task)
            call_task.add_done_callback(
                lambda completed_task: self._discard_active_call(
                    completed_task,
                    request=request,
                )
            )
        finally:
            self._lifecycle_condition.release()
        try:
            done, _pending = await asyncio.wait((call_task,), timeout=call_deadline - loop.time())
            if call_task not in done:
                call_task.cancel()
                self._isolated_calls.add(call_task)
                return self._emit_provider_result(
                    request,
                    ModelProviderFailure(
                        ModelProviderFailureReason.DEADLINE_EXCEEDED,
                        request_hash=request.request_hash,
                        provider_input_hash=request.provider_input_hash,
                    ),
                )
        except BaseException as exc:
            call_task.cancel()
            if not call_task.done():
                self._isolated_calls.add(call_task)
            self._emit_provider_terminal_exception(
                request,
                exc,
                failure_stage="call_wait",
            )
            raise

        call_exception = None
        call_control_failure: BaseException | None = None
        response: object | None = None
        try:
            response = call_task.result()
        except ModelContentReceiverError as exc:
            self._emit_provider_terminal_exception(request, exc, failure_stage="content_receiver")
            raise
        except (ExecutionBudgetExhausted, asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
            self._emit_provider_terminal_exception(
                request,
                exc,
                failure_stage="provider_result",
            )
            raise
        except BaseException as exc:
            call_control_failure = _preserved_control_flow_failure(exc)
            if call_control_failure is None:
                call_exception = exception_diagnostic_from_exception(exc)
        if call_control_failure is not None:
            self._emit_provider_terminal_exception(
                request,
                call_control_failure,
                failure_stage="provider_result",
            )
            raise call_control_failure
        if call_exception is not None:
            return self._emit_provider_result(
                request,
                ModelProviderFailure(
                    ModelProviderFailureReason.PROVIDER_EXCEPTION,
                    request_hash=request.request_hash,
                    provider_input_hash=request.provider_input_hash,
                    exception=call_exception,
                ),
                exception_diagnostic=call_exception,
            )

        contract_control_failure: BaseException | None = None
        contract_exception: BaseException | None = None
        try:
            validated_response = _model_provider_response_contract(
                response,
                adapter_ref=self._adapter_ref,
                request=request,
            )
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
            self._emit_provider_terminal_exception(
                request,
                exc,
                failure_stage="response_contract",
            )
            raise
        except BaseException as exc:
            contract_control_failure = _preserved_control_flow_failure(exc)
            contract_exception = exc
        else:
            if isinstance(validated_response, ModelProviderResponse) and loop.time() >= call_deadline:
                validated_response = ModelProviderFailure(
                    ModelProviderFailureReason.DEADLINE_EXCEEDED,
                    request_hash=request.request_hash,
                    provider_input_hash=request.provider_input_hash,
                )
            return self._emit_provider_result(request, validated_response)
        if contract_control_failure is not None:
            self._emit_provider_terminal_exception(
                request,
                contract_control_failure,
                failure_stage="response_contract",
            )
            raise contract_control_failure
        if contract_exception is not None:
            self._emit_provider_event(
                event_name=DiagnosticEventName.INTERNAL_FAILURE,
                request=request,
                status="failed",
                context={"component": "model.provider", "failure_stage": "response_contract"},
                exception=contract_exception,
            )
        return self._emit_provider_result(request, _response_contract_failure(request))

    def _emit_provider_result(
        self,
        request: ModelProviderRequest,
        result: ModelProviderResponse | ModelProviderFailure,
        *,
        exception: BaseException | None = None,
        exception_diagnostic: ExceptionDiagnostic | None = None,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """只输出 provider 结果的引用、计数和固定原因，原样返回业务 DTO。"""

        self._emit_provider_event(
            event_name=DiagnosticEventName.MODEL_PROVIDER_RESPONSE,
            request=request,
            status="success" if isinstance(result, ModelProviderResponse) else "failed",
            context={
                "adapter_ref": self._adapter_ref,
                "request_hash": result.request_hash,
                "provider_input_hash": result.provider_input_hash,
                **(
                    {"finish_reason": result.finish_reason, "output_characters": len(result.output_text)}
                    if isinstance(result, ModelProviderResponse)
                    else {
                        "reason": result.reason,
                        "upstream_reason": result.upstream_reason,
                        "upstream_http_status": result.upstream_http_status,
                        "attempt_count": result.attempt_count,
                        **({"error_code": result.response_issue.value} if result.response_issue is not None else {}),
                        **({"input_token_count": result.input_capacity.input_tokens,
                            "reserved_output_tokens": result.input_capacity.output_tokens,
                            "context_token_limit": result.input_capacity.context_tokens}
                           if result.input_capacity is not None else {}),
                    }
                ),
            },
            exception=exception if exception is not None else exception_diagnostic,
        )
        return result

    def _emit_provider_terminal_exception(
        self,
        request: ModelProviderRequest,
        exception: BaseException,
        *,
        failure_stage: str,
    ) -> None:
        """为不生成失败 DTO 的退出路径补齐唯一 provider 终态诊断。"""

        self._emit_provider_event(
            event_name=DiagnosticEventName.MODEL_PROVIDER_RESPONSE,
            request=request,
            status="cancelled" if isinstance(exception, asyncio.CancelledError) else "failed",
            context={
                "adapter_ref": self._adapter_ref,
                "failure_stage": failure_stage,
            },
            exception=exception,
        )

    def _emit_provider_request(self, request: ModelProviderRequest, *, status: str) -> None:
        """计量含宿主观测的中立消息投影；提供方随后可能合并系统段，日志不包含正文。"""

        message_count = characters = 0
        for message in request.native_request.provider_messages():
            message_count += 1
            characters += len(message.content_text)
        self._emit_provider_event(
            event_name=DiagnosticEventName.MODEL_PROVIDER_REQUEST,
            request=request,
            status=status,
            context={
                "adapter_ref": self._adapter_ref,
                "request_hash": request.request_hash,
                "provider_input_hash": request.provider_input_hash,
                "model_config_ref": request.model_config_ref,
                "invocation_form": "native_tools",
                "input_message_count": message_count,
                "input_characters": characters,
            },
        )

    def _emit_provider_event(
        self,
        *,
        event_name: str,
        request: ModelProviderRequest,
        status: str,
        context: object,
        exception: BaseException | ExceptionDiagnostic | None = None,
    ) -> None:
        """隔离模型诊断输出故障，不改变 provider 控制流。"""

        emitter = self._diagnostic_emitter
        if emitter is None:
            return
        try:
            emitter(
                DiagnosticEvent(
                    event_name=event_name,
                    trace_id=request.invocation.trace_id,
                    operation_id=request.invocation.invocation_ref,
                    status=status,
                    context=project_diagnostic_metadata_v1(context),
                    exception=None if exception is None else project_exception_metadata_v1(exception),
                )
            )
        except BaseException:
            return

    def _discard_active_call(
        self,
        task: asyncio.Task[object],
        *,
        request: ModelProviderRequest,
    ) -> None:
        """移除已结束调用，以原请求的冻结身份记录无人等待的迟到异常。

        回调与关闭运行于同一事件循环，集合更新不含 await，关闭不会观察到半更新状态。
        """

        was_isolated = task in self._isolated_calls
        self._active_calls.discard(task)
        self._isolated_calls.discard(task)
        if not was_isolated:
            return
        try:
            late_failure = task.exception()
        except asyncio.CancelledError:
            return
        except BaseException as exc:
            late_failure = exc
        if late_failure is None:
            return
        self._emit_provider_event(
            event_name=DiagnosticEventName.INTERNAL_FAILURE,
            request=request,
            status="failed",
            context={
                "component": "model.provider",
                "failure_stage": "isolated_call_terminal",
            },
            exception=late_failure,
        )

    async def aclose(self) -> None:
        """阻断新调用，有界等待在途调用结束，再释放实现。

        自然等待、取消后等待和具体关闭各占不超过 min(配置 timeout_seconds, 30 秒) 的预算；
        自然等待不主动取消调用。两轮等待仍未退出时，报告固定失败并由唯一延迟清理持有实现，
        等调用真实结束再串行关闭。普通超时或失败以脱敏异常组报告，受保护控制流继续传播。

        closed 只表示关闭流程发布终态，延迟任务可能仍在运行。重复关闭观察同一任务，必要时报告
        已保存失败；仅未调度的关闭会重新调度，已执行的关闭失败不重试，也不重复释放资源。
        没有资源、其他调用正在关闭或观察没有可报告失败时正常返回。
        """

        monitor_deferred_cleanup = False
        monitor_deferred_close = False
        provider: _UntrustedModelProviderPort | None
        active_calls: tuple[asyncio.Task[object], ...]
        async with self._lifecycle_condition:
            if self._state == "closed":
                if self._deferred_cleanup_task is not None or self._deferred_cleanup_factory is not None:
                    monitor_deferred_cleanup = True
                elif self._deferred_close_task is not None:
                    monitor_deferred_close = True
                elif self._close_pending is None:
                    return
            if self._state == "closing":
                return
            if (not monitor_deferred_cleanup and not monitor_deferred_close
                    and self._state not in {"new", "started", "closed"}):
                raise RuntimeError("模型 provider 生命周期状态非法")
            if monitor_deferred_cleanup or monitor_deferred_close:
                provider = None
                close = None
                active_calls = ()
            else:
                self._state = "closing"
                provider = self._provider
                self._provider = None
                close = self._close_pending
                active_calls = tuple(self._active_calls)

        failures: list[BaseException] = []
        if monitor_deferred_cleanup:
            deferred_cleanup_failure = await self._wait_for_deferred_cleanup()
            if deferred_cleanup_failure is not None:
                failures.append(deferred_cleanup_failure)
            if failures:
                raise BaseExceptionGroup("模型 provider 延迟清理失败", failures)
            return
        if monitor_deferred_close:
            deferred_close_failure = await self._wait_for_deferred_close()
            if deferred_close_failure is not None:
                failures.append(deferred_close_failure)
            if failures:
                raise BaseExceptionGroup("模型 provider 延迟关闭失败", failures)
            return
        protected_control_flow_active = False
        try:
            pending_calls: set[asyncio.Task[object]] = set()
            drain_cancellation: BaseException | None = None
            try:
                if active_calls:
                    _done_calls, pending_calls = await asyncio.wait(
                        active_calls,
                        timeout=self._lifecycle_timeout_seconds,
                    )
                if pending_calls:
                    failures.append(_provider_close_failure("MODEL_PROVIDER_ACTIVE_CALL_DRAIN_TIMEOUT"))
                for task in pending_calls:
                    task.cancel()
                    task.add_done_callback(consume_detached_task_result)
                if pending_calls:
                    _cancelled_calls, pending_calls = await asyncio.wait(
                        pending_calls,
                        timeout=self._lifecycle_timeout_seconds,
                    )
            except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as cancellation:
                drain_cancellation = cancellation
            if drain_cancellation is not None:
                # 外层 shutdown 预算可取消 drain 等待，但不能同时遗失在途调用和 provider 的最后所有权。
                protected_control_flow_active = True
                pending_calls = {task for task in active_calls if not task.done()}
                for task in pending_calls:
                    task.cancel()
                    task.add_done_callback(consume_detached_task_result)
            if (pending_calls or drain_cancellation is not None) and provider is not None:
                scheduling_failure: BaseException | None = None
                try:
                    self._register_active_call_cleanup(pending_calls, provider)
                except BaseException as error:
                    scheduling_failure = error
                if scheduling_failure is not None:
                    control_failure = _preserved_control_flow_failure(scheduling_failure)
                    if drain_cancellation is not None:
                        failure = control_failure or _provider_close_failure(
                            "MODEL_PROVIDER_DEFERRED_CLOSE_FAILED", scheduling_failure
                        )
                        emit_model_lifecycle_failure(
                            self._diagnostic_emitter, *failures,
                            scheduling_failure if control_failure is not None else None,
                        )
                        raise BaseExceptionGroup(
                            "模型 provider 取消与清理调度同时失败", [drain_cancellation, failure]
                        ) from None
                    if control_failure is not None:
                        protected_control_flow_active = True
                        emit_model_lifecycle_failure(self._diagnostic_emitter, *failures, scheduling_failure)
                        raise control_failure from None
                    failures.append(_provider_close_failure("MODEL_PROVIDER_DEFERRED_CLOSE_FAILED", scheduling_failure))
                provider = None
            if drain_cancellation is not None:
                emit_model_lifecycle_failure(self._diagnostic_emitter, *failures)
                raise drain_cancellation
            if provider is not None or close is not None:
                close_control_failure: BaseException | None = None
                try:
                    if provider is not None:
                        # 关闭属性读取失败时，仍需持有尚未调度的原资源。
                        owned_provider = provider
                        await self._close_provider(lambda: owned_provider.aclose())
                    elif close is not None:
                        await self._close_provider(close)
                except _HardDeadlineExceeded as exc:
                    failures.append(_provider_close_failure(str(exc), exc))
                except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
                    protected_control_flow_active = True
                    emit_model_lifecycle_failure(self._diagnostic_emitter, *failures)
                    raise
                except BaseException as exc:
                    close_control_failure = _preserved_control_flow_failure(exc)
                    if close_control_failure is None:
                        failures.append(_provider_close_failure("MODEL_PROVIDER_CLOSE_FAILED", exc))
                    else:
                        emit_model_lifecycle_failure(self._diagnostic_emitter, *failures, exc)
                if close_control_failure is not None:
                    protected_control_flow_active = True
                    raise close_control_failure
        finally:

            def publish_closed() -> None:
                """由当前资源所有者发布终态；通知与取消保留交给公共原语。"""
                self._state = "closed"

            try:
                await publish_condition_terminal_state(
                    self._lifecycle_condition,
                    publish_closed,
                    protected_control_flow_active=protected_control_flow_active,
                )
            except asyncio.CancelledError:
                emit_model_lifecycle_failure(self._diagnostic_emitter, *failures)
                raise
        if failures:
            raise BaseExceptionGroup("模型 provider 资源关闭失败", failures)


def build_model_provider(
    plan: PreparedModelProviderPlan,
    diagnostic_emitter: DiagnosticEmitter | None = None,
) -> ModelProviderPort | None:
    """从准备计划构造延迟运行端口；禁用时返回空。

    组合期不调用工厂，具体实现由 astart 创建。可选诊断端注入生命周期及安全上游客户端，
    资源在关闭流程中按所有权释放。
    """

    if not plan.provider_enabled:
        return None
    return _RegisteredModelProvider(plan, diagnostic_emitter)
