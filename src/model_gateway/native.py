"""在已登记提供方和共享资源许可上实现中立原生模型端口。"""

from asyncio import CancelledError
from collections.abc import Callable
from dataclasses import asdict, replace
from hashlib import sha256
from time import monotonic_ns

from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.observability.diagnostics import (
    DiagnosticEmitter,
    DiagnosticEvent,
    DiagnosticEventName,
    ModelGatewayPhase,
    project_diagnostic_metadata_v1,
)
from agent_contracts.observability.execution_context import current_execution_correlation
from agent_contracts.runtime.execution_budget import ExecutionBudgetExhausted
from agent_contracts.runtime.execution_dispatch import (
    ExternalCallDispatch,
    ExternalCallKind,
    record_external_dispatch,
    record_model_usage,
)
from agent_contracts.runtime.model import (
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderInvocationContext,
    ModelProviderPort,
    ModelProviderRequest,
    ModelResponseIssue,
)
from agent_contracts.runtime.model_configuration import ModelGeneration
from agent_contracts.runtime.model_output import ModelStreamEvent, observe_model_stream
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, native_request_fields
from agent_runtime.errors import (
    ModelInputPrecheckFailed,
    ModelInputTooLarge,
    ModelNotDispatched,
    ModelResponseEmpty,
    ModelResponseInvalid,
    ModelUnavailable,
)
from model_gateway.admission import ModelAdmissionUnavailable, ModelResourceAdmission
from model_gateway.providers.contracts import ModelProviderCompiledContract, NativeModelInputValidator


class NativeModelGateway:
    """提供方生命周期由组合根持有；此端口只编译、准入并派发一个模型轮次。"""

    def __init__(self, *, provider: ModelProviderPort, contract: ModelProviderCompiledContract,
                 admission: ModelResourceAdmission, new_ref: Callable[[str], str],
                 diagnostic_emitter: DiagnosticEmitter | None = None,
                 generation: ModelGeneration | None = None) -> None:
        """多个根任务及子任务共用同一模型资源的容量准入。"""
        self._provider, self._contract, self._admission, self._new_ref = provider, contract, admission, new_ref
        self._diagnostic_emitter = diagnostic_emitter
        self._generation = generation

    def validate_request(self, request: ModelRequest) -> None:
        """检查完整消息、工具及私有续接容量，不创建资源或占用模型许可。"""
        self._validated_payload(request)

    def _validated_payload(self, request: ModelRequest) -> bytes:
        """容量检查与请求身份共用同一次完整编码，协议预检仍由提供方负责。"""
        payload = canonical_json_bytes(asdict(request, dict_factory=native_request_fields))
        if len(payload) > request.max_input_bytes:
            raise ModelInputTooLarge("model_context_capacity_exhausted")
        if not isinstance(self._provider, NativeModelInputValidator):
            raise ModelNotDispatched("native_input_validation_unavailable")
        if self._generation is None:
            self._provider.validate_native_request(request, temperature=self._contract.temperature)
        else:
            self._provider.validate_native_request(request, temperature=self._contract.temperature,
                                                   generation=self._generation)
        return payload

    def _compile(self, request: ModelRequest) -> ModelProviderRequest:
        """输入身份覆盖完整原生历史及工具定义，提供方不得只按正文复用结果。"""
        correlation = current_execution_correlation()
        if correlation is not None:
            request = replace(request, trace_id=correlation.trace_id)
        payload = self._validated_payload(request)
        invocation = ModelProviderInvocationContext(request.trace_id, self._new_ref("minv"))
        request_hash = "native_" + sha256(payload).hexdigest()[:24]
        return ModelProviderRequest(
            temperature=self._contract.temperature, request_hash=request_hash,
            model_config_ref=self._contract.model_config_ref, invocation=invocation, native_request=request,
            generation=self._generation)

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """经共享资源准入派发原生轮次，将完整模型输出及工具调用交给 runtime。"""
        compiled = self._compile(request)
        wait_started = monotonic_ns()
        admitted = False
        dispatched = False
        try:
            async with self._admission.exclusive(resource_ref=self._contract.resource_ref,
                                                  timeout_seconds=self._contract.timeout_seconds):
                admitted = True
                self._emit_phase(compiled, phase=ModelGatewayPhase.ADMISSION_WAIT,
                                 started=wait_started, status="succeeded")
                compiled_record = asdict(compiled, dict_factory=native_request_fields)
                await record_external_dispatch(ExternalCallDispatch(
                    ExternalCallKind.MODEL, compiled.invocation.invocation_ref,
                    sha256(canonical_json_bytes(compiled_record)).hexdigest()))
                dispatched = True
                provider_started = monotonic_ns()
                times: dict[str, int] = {}
                counts: dict[str, int] = {"content_chunk_count": 0}

                def arrived(event: ModelStreamEvent, value: int | None) -> None:
                    """生成事件与正文分片分别计数；用量只接收提供方已经验证的整数。"""
                    if event in {"input_token_count", "output_token_count", "reasoning_token_count"}:
                        if value is not None:
                            counts[event] = value
                        else:
                            counts.pop(event, None)
                        return
                    now = monotonic_ns()
                    if event == "request_started":
                        times[event] = now
                    elif event == "generation":
                        counts["generation_event_count"] = counts.get("generation_event_count", 0) + 1
                        if "generation" not in times:
                            times["generation"] = now
                            self._emit_phase(compiled, phase=ModelGatewayPhase.FIRST_GENERATION,
                                             started=provider_started, status="succeeded")
                    elif event == "content":
                        counts["content_chunk_count"] += 1
                        if "content" in times:
                            return
                        times["content"] = now
                        self._emit_phase(compiled, phase=ModelGatewayPhase.FIRST_PUBLIC_CONTENT,
                                         started=provider_started, status="succeeded")

                def stream_context() -> dict[str, object]:
                    """提供方调用内的局部区间；缺少阶段不补零，也不把总输出换算成正文速率。"""
                    context: dict[str, object] = dict(counts)
                    requested = times.get("request_started")
                    if requested is not None:
                        context["generation_event_count"] = counts.get("generation_event_count", 0)
                        context["provider_precheck_ms"] = (requested - provider_started) // 1_000_000
                        for event, name in (("generation", "request_first_generation_ms"),
                                            ("content", "request_first_content_ms")):
                            if event in times:
                                context[name] = (times[event] - requested) // 1_000_000
                    if "input_token_count" in counts or "output_token_count" in counts:
                        context["token_count_source"] = "provider"
                    return context

                try:
                    with observe_model_stream(arrived):
                        result = await self._provider.generate(compiled)
                except BaseException as error:
                    self._emit_phase(compiled, phase=ModelGatewayPhase.PROVIDER_EXECUTION, started=provider_started,
                                     status="cancelled" if isinstance(error, CancelledError) else "failed",
                                     context=stream_context())
                    raise
                context = stream_context()
                if not isinstance(result, ModelProviderFailure):
                    context["finish_reason"] = result.native_turn.finish_reason
                    for direction in ("input", "output"):
                        count = getattr(result.native_turn.usage, direction + "_tokens")
                        if count is not None:
                            context[direction + "_token_count"] = count
                            context["token_count_source"] = "provider"
                if (not isinstance(result, ModelProviderFailure)
                        and result.native_turn.finish_reason == "stop" and result.native_turn.message.tool_calls):
                    # 提供方返回前必须收齐终态；ToolCall 构造已严格解析 JSON，截断轮次不能声明参数可用。
                    self._emit_phase(compiled, phase=ModelGatewayPhase.TOOL_PARAMETERS_READY,
                                     started=provider_started, status="succeeded")
                self._emit_phase(compiled, phase=ModelGatewayPhase.PROVIDER_EXECUTION, started=provider_started,
                                 status="failed" if isinstance(result, ModelProviderFailure) else "succeeded",
                                 context=context)
        except BaseException as error:
            if not admitted:
                self._emit_phase(compiled, phase=ModelGatewayPhase.ADMISSION_WAIT, started=wait_started,
                                 status="cancelled" if isinstance(error, CancelledError) else "failed")
            if isinstance(error, ExecutionBudgetExhausted | ModelAdmissionUnavailable):
                failure = ModelUnavailable if dispatched else ModelNotDispatched
                raise failure("model_unavailable") from None
            raise
        if (isinstance(result, ModelProviderFailure)
                and result.reason is ModelProviderFailureReason.INPUT_CAPACITY_EXCEEDED):
            raise ModelInputTooLarge("model_context_capacity_exhausted", capacity=result.input_capacity)
        if (isinstance(result, ModelProviderFailure)
                and result.reason is ModelProviderFailureReason.INPUT_PRECHECK_FAILED):
            raise ModelInputPrecheckFailed("model_input_precheck_failed")
        if isinstance(result, ModelProviderFailure):
            if result.response_issue is not None:
                if result.response_usage is not None:
                    await record_model_usage(compiled.invocation.invocation_ref, result.response_usage)
                if result.response_issue is ModelResponseIssue.EMPTY:
                    raise ModelResponseEmpty(ModelResponseInvalid.reason)
                raise ModelResponseInvalid(ModelResponseInvalid.reason)
            raise ModelUnavailable("model_response_unavailable")
        await record_model_usage(compiled.invocation.invocation_ref, result.native_turn.usage)
        return result.native_turn

    def _emit_phase(self, request: ModelProviderRequest, *, phase: ModelGatewayPhase,
                    started: int, status: str, context: dict[str, object] | None = None) -> None:
        """记录同进程单调区间和安全计数；观测故障不改变模型调用及取消语义。"""
        if self._diagnostic_emitter is None:
            return
        try:
            correlation = current_execution_correlation()
            self._diagnostic_emitter(DiagnosticEvent(
                event_name=DiagnosticEventName.MODEL_GATEWAY_PHASE,
                trace_id=request.invocation.trace_id,
                operation_id=request.invocation.invocation_ref,
                status=status,
                context=project_diagnostic_metadata_v1({
                    "phase": phase,
                    "duration_ms": (monotonic_ns() - started) // 1_000_000,
                    "model_config_ref": request.model_config_ref,
                    "invocation_ref": request.invocation.invocation_ref,
                    **(context or {}),
                    **(correlation.metadata() if correlation else {}),
                }),
            ))
        except BaseException:
            return
