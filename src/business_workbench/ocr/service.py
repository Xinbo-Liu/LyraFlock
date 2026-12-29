"""OCR 单消费者应用服务；插件、账号和存储通过明确的宿主职责连接。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Protocol

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.observability.diagnostics import DiagnosticEmitter
from agent_contracts.observability.ocr import emit_ocr_phase
from agent_contracts.plugins.models import PluginBinaryResource, PluginCallContext, PluginResult, PluginToolContribution
from agent_contracts.plugins.ocr import OCR_RESULT_CONTRACT, OCR_SCOPE
from agent_contracts.runtime.native_model import read_json_object
from app.application.plugins.configuration_policy import PluginConfigurationNotFound
from app.application.plugins.manager import PluginUnavailable
from app.observability.diagnostics import emit_diagnostic
from app.schemas.plugin_configuration import PluginConfigurationRevision
from business_workbench.accounts import AccountError, AccountOperationReader, OperationActor
from business_workbench.context import workbench_scope_refs
from business_workbench.diagnostic_events import WorkbenchFailureV1, emit_workbench_failure_v1
from business_workbench.ocr.contracts import OcrError, OcrSelectionRequest
from business_workbench.ocr.store import ClaimedImage, OcrConsumerBusy, OcrStore
from internal_plugins.ocr.models import (
    OcrExecutionSelection,
    OcrModelOption,
    OcrModelOptions,
    OcrPluginConfiguration,
    OcrRuntimeCatalog,
)


class OcrPluginPort(Protocol):
    """借用组合根唯一的 PluginManager，不另建插件管理器或客户端生命周期。"""

    def snapshot(self) -> tuple[PluginToolContribution, ...]:
        """读取同一插件管理器的当前贡献与固定执行身份。"""
        ...

    async def invoke(self, expected: PluginToolContribution, arguments_json: str, context: PluginCallContext,
                     *, authorize: Callable[[], Awaitable[bool]]) -> PluginResult:
        """管理器核对绑定、预算和调用前授权；结果采用前的权限检查由工作台负责。"""
        ...


class OcrService:
    """一个实例只有一个持租约的串行消费者；进程中断不会自动重放未知结果。"""

    def __init__(self, store: OcrStore, plugins: OcrPluginPort, accounts: AccountOperationReader, *,
                 configuration: Callable[[], Awaitable[PluginConfigurationRevision]],
                 diagnostic_emitter: DiagnosticEmitter = emit_diagnostic) -> None:
        self.store, self.plugins, self.accounts = store, plugins, accounts
        self.configuration = configuration
        self.diagnostic_emitter = diagnostic_emitter
        self.owner = new_uuidv7_v1()
        self._wake, self._stop = asyncio.Event(), asyncio.Event()
        self._accepting = False
        self._consumer_release_pending = False
        self._runner: asyncio.Task[None] | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._current: ClaimedImage | None = None
        self._call: asyncio.Task[PluginResult] | None = None
        self._failure_code: str | None = None

    @property
    def accepting(self) -> bool:
        """关闭、丢租约或授权服务异常后，不再受理新的任务操作。"""
        return self._accepting

    def binding(self) -> PluginToolContribution:
        """只选择当前明确供宿主调用且满足 OCR 结果合同的唯一工具。"""
        if not self._accepting:
            raise OcrError("ocr_service_unavailable", 503)
        matches = tuple(item for item in self.plugins.snapshot()
            if item.spec.tool_ref == "ocr.recognize" and item.result_contract_ref == OCR_RESULT_CONTRACT
            and not item.model_callable)
        if len(matches) != 1:
            raise OcrError("ocr_engine_unavailable", 503)
        return matches[0]

    async def models(self) -> OcrModelOptions:
        """读取一次实例策略及活动部署，不在每张图片或流式片段中查配置。"""
        try:
            current = await self.configuration()
        except PluginConfigurationNotFound:
            raise OcrError("ocr_policy_unconfigured", 409) from None
        policy = current.configuration
        if not isinstance(policy, OcrPluginConfiguration):
            raise OcrError("ocr_configuration_invalid", 503)
        if not policy.enabled:
            raise OcrError("ocr_disabled", 409)
        catalog = OcrRuntimeCatalog.model_validate(read_json_object(self.binding().binding_identity))
        deployed = {model.model_ref: model for model in catalog.models}
        options = []
        for model in policy.models:
            if model.model_ref not in deployed:
                raise OcrError("ocr_configuration_invalid", 503)
            if model.enabled:
                options.append(OcrModelOption(model=deployed[model.model_ref], modes=model.modes,
                    default_mode=model.default_mode, parameters=model.parameters,
                    availability=catalog.availability[model.model_ref]))
        return OcrModelOptions(configuration_revision=current.revision, default_model=policy.default_model,
                              models=tuple(options), deployed_models=catalog.models)

    async def select(self, request: OcrSelectionRequest) -> OcrExecutionSelection:
        """受理前校验版本与模型能力，不自动替换过期选择、模式或不可用模型。"""
        options = await self.models()
        if request.configuration_revision != options.configuration_revision:
            raise OcrError("ocr_configuration_conflict")
        option = next((item for item in options.models if item.model.model_ref == request.model_ref), None)
        if (option is None or request.mode not in option.modes
                or not option.model.capabilities.supports(request.recognition)):
            raise OcrError("ocr_selection_invalid", 422)
        if option.availability != "ready":
            raise OcrError(option.availability, 503)
        return OcrExecutionSelection(configuration_revision=options.configuration_revision,
                                     model=option.model, mode=request.mode, parameters=option.parameters,
                                     recognition=request.recognition)

    async def execution(self, request: OcrSelectionRequest) -> tuple[PluginToolContribution, OcrExecutionSelection]:
        """同一事件循环检查点固定策略与活动绑定，之后上传和排队不再重新选择。"""
        selection = await self.select(request)
        return self.binding(), selection

    def notify(self) -> None:
        """事务提交后唤醒消费者；空队列不通过持续轮询消耗数据库资源。"""
        self._wake.set()

    @asynccontextmanager
    async def authorized(self, actor: OperationActor) -> AsyncIterator[None]:
        """原授权上限与当前账号权限取交集，短事务检查点覆盖结果采用或正文读取。"""
        async with self.accounts.operation_actor_checkpoint(actor) as current:
            if OCR_SCOPE not in actor.scope_refs or OCR_SCOPE not in workbench_scope_refs(current.role):
                raise OcrError("ocr_access_revoked", 403)
            yield

    async def astart(self) -> None:
        """在插件和数据库已启动后调用；关闭必须先于插件和连接池释放。"""
        if self._runner is not None or self._stop.is_set():
            raise RuntimeError("ocr_service_already_started")
        await self.store.astart()
        try:
            interrupted = await self.store.acquire_consumer(self.owner)
        except OcrConsumerBusy as busy:
            # 旧进程异常退出后，只有 OCR 等待原租约。其余路由无需随它重启。
            self._runner = asyncio.create_task(self._consume(busy.retry_seconds))
            return
        finally:
            # 获取失败时事务可能已提交；关闭仍需按当前消费者身份释放。
            self._consumer_release_pending = True
        self._activate(interrupted)
        self._runner = asyncio.create_task(self._consume())

    def _activate(self, interrupted: tuple[str, ...]) -> None:
        """事务完成并复核接管后才启用接口和心跳。"""
        for attempt_ref in interrupted:
            emit_ocr_phase(self.diagnostic_emitter, attempt_ref, "result", "failed", reason="ocr_interrupted_unknown")
        self._accepting = True
        self._wake.set()
        self._heartbeat = asyncio.create_task(self._watch())

    def _request_stop(self, code: str) -> None:
        """停止受理并保留在途调用的首次终止原因，重复关闭不改写故障。"""
        self._accepting = False
        if not self._stop.is_set():
            self._failure_code = code if self._current is None else self._failure_code or code
        self._stop.set()
        self._wake.set()
        if self._call is not None:
            self._call.cancel()

    async def aclose(self) -> None:
        """先停止受理并结束在途任务，再释放消费者租约；保留尚未开始的持久队列。"""
        self._request_stop("ocr_interrupted_unknown")
        tasks = tuple(task for task in (self._runner, self._heartbeat) if task is not None)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        if self._consumer_release_pending:
            await self.store.release_consumer(self.owner)
            self._consumer_release_pending = False
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            raise BaseExceptionGroup("OCR_SHUTDOWN_FAILED", failures)

    async def cancel(self, batch_ref: str, actor: OperationActor, *, request_trace_id: str) -> None:
        """授权取消先写数据库，再关联并终止受影响的调用。"""
        async with self.authorized(actor):
            cancelled = await self.store.cancel(batch_ref, actor)
        self._cancelled(batch_ref, cancelled, "ocr_cancelled", request_trace_id)

    async def delete(self, batch_ref: str, actor: OperationActor, *, request_trace_id: str) -> None:
        """删除事务提交后只取消它实际终止的尝试。"""
        async with self.authorized(actor):
            cancelled = await self.store.delete(batch_ref, actor)
        self._cancelled(batch_ref, cancelled, "ocr_deleted", request_trace_id)

    def _cancelled(self, batch_ref: str, attempts: tuple[str, ...], reason: str, request_trace_id: str) -> None:
        """把一次已提交的取消或删除关联到各尝试，并向本实例的调用传播取消。"""
        if self._current is not None and self._current.attempt_ref in attempts and self._call is not None:
            self._failure_code = self._failure_code or reason
            self._call.cancel()
        for attempt_ref in attempts:
            emit_ocr_phase(self.diagnostic_emitter, attempt_ref, "cancel", "cancelled",
                           reason=reason, batch_ref=batch_ref, request_trace_id=request_trace_id)

    async def _watch(self) -> None:
        """固定心跳维持单消费者，并在浏览器离线时继续观察撤权及取消。"""
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5)
                    break
                except TimeoutError:
                    pass
                await self.store.renew_consumer(self.owner)
                current = self._current
                if current is None or self._call is None:
                    continue
                failure_code = "ocr_cancelled"
                allowed = await self.store.active(current.attempt_ref, self.owner)
                if allowed:
                    try:
                        async with self.authorized(current.actor):
                            pass
                    except AccountError:
                        allowed = False
                        failure_code = "ocr_access_revoked"
                    except OcrError as error:
                        if error.status != 403:
                            raise
                        allowed = False
                        failure_code = error.code
                if not allowed and self._current is current and self._call is not None:
                    self._failure_code = self._failure_code or failure_code
                    self._call.cancel()
        except Exception as error:
            code = ("ocr_consumer_lease_lost" if isinstance(error, OcrError)
                    and error.code == "ocr_consumer_lease_lost" else "ocr_consumer_failed")
            emit_workbench_failure_v1(error, trace_id="ocr_" + self.owner, failure=WorkbenchFailureV1.OCR_HEARTBEAT)
            self._request_stop(code)

    async def _consume(self, lease_delay: float | None = None) -> None:
        """严格逐图，旧租约到期后仅重试取得所有权，不重新调用中断的模型请求。"""
        try:
            if lease_delay is not None:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=lease_delay)
                    return
                except TimeoutError:
                    pass
                interrupted = await self.store.acquire_consumer(self.owner)
                if self._stop.is_set():
                    return
                self._activate(interrupted)
            while not self._stop.is_set():
                self._wake.clear()
                image = await self.store.claim(self.owner)
                if self._stop.is_set():
                    if image is not None:
                        await self.store.defer_unstarted(image.attempt_ref, self.owner)
                    break
                if image is None:
                    await self._wake.wait()
                    continue
                await self._recognize(image)
        except Exception as error:
            code = ("ocr_consumer_lease_lost" if isinstance(error, OcrError)
                    and error.code == "ocr_consumer_lease_lost" else "ocr_consumer_failed")
            emit_workbench_failure_v1(error, trace_id="ocr_" + self.owner, failure=WorkbenchFailureV1.OCR_CONSUMER)
            self._request_stop(code)

    def _execution_binding(self, image: ClaimedImage) -> PluginToolContribution:
        """核对受理时固定的工具合同和模型身份，再交给当前已就绪的适配器。"""
        current = self.binding()
        try:
            original = OcrRuntimeCatalog.model_validate(read_json_object(image.binding.binding_identity))
        except ValueError:
            raise OcrError("plugin_contract_changed") from None
        if image.selection.model not in original.models:
            raise OcrError("ocr_configuration_invalid")
        if replace(image.binding, binding_identity=current.binding_identity) != current:
            raise OcrError("ocr_engine_revision_changed")
        return current

    async def _finish(
        self, image: ClaimedImage, value: bytes | None = None, *,
        degraded: bool = False, failure_code: str | None = None,
    ) -> None:
        """以数据库已确认的状态记录结果采用；失败时保留消费者的原始异常路径。"""
        started = time.monotonic()
        try:
            outcome = await self.store.finish(image.attempt_ref, self.owner, value=value,
                                              degraded=degraded, failure_code=failure_code)
        except Exception as error:
            emit_ocr_phase(self.diagnostic_emitter, image.attempt_ref, "persistence", "failed",
                           reason=error.code if isinstance(error, OcrError) else "ocr_result_write_failed",
                           duration_ms=int((time.monotonic() - started) * 1000))
            raise
        emit_ocr_phase(self.diagnostic_emitter, image.attempt_ref, "result", outcome.state or "rejected",
                       reason=outcome.reason, duration_ms=int((time.monotonic() - started) * 1000))

    async def _recognize(self, image: ClaimedImage) -> None:
        """按冻结选择调用插件，再以当前授权及尝试状态裁决结果是否采用。"""
        self._current, self._failure_code = image, None
        started = time.monotonic()
        selection = image.selection
        emit_ocr_phase(self.diagnostic_emitter, image.attempt_ref, "queue_wait", "completed",
                       duration_ms=image.queue_wait_ms, batch_ref=image.batch_ref, image_ref=image.image_ref,
                       adapter=selection.model.adapter, mode=selection.mode,
                       configuration_revision=selection.configuration_revision,
                       deployment_revision=selection.model.deployment_revision,
                       timeout_ms=int(selection.parameters.timeout_seconds * 1000))
        try:
            async def authorize() -> bool:
                try:
                    async with self.authorized(image.actor):
                        return await self.store.active(image.attempt_ref, self.owner)
                except AccountError:
                    return False
                except OcrError as error:
                    if error.status != 403:
                        raise
                    return False

            context = PluginCallContext(image.attempt_ref, image.attempt_ref,
                                        started + selection.parameters.timeout_seconds,
                                        (PluginBinaryResource(image.image_ref, image.media_type, image.content),))
            try:
                current_binding = self._execution_binding(image)
            except OcrError as error:
                emit_ocr_phase(self.diagnostic_emitter, image.attempt_ref, "binding", "failed", reason=error.code)
                await self._finish(image, failure_code=error.code)
                return
            self._call = asyncio.create_task(self.plugins.invoke(current_binding,
                dumps_canonical_json({"resource_ref": image.image_ref,
                    "selection": selection.model_dump(mode="json")}), context, authorize=authorize))
            try:
                result = await self._call
            except asyncio.CancelledError:
                await self._finish(image, failure_code=self._failure_code or "ocr_cancelled")
                return
            except PluginUnavailable as error:
                await self._finish(image, failure_code=error.code)
                return
            except Exception:
                emit_ocr_phase(self.diagnostic_emitter, image.attempt_ref, "engine", "failed",
                               reason="ocr_consumer_failed")
                raise
            try:
                async with self.authorized(image.actor):
                    if result.status in {"success", "degraded"} and result.value_json is not None:
                        await self._finish(
                            image, result.value_json.encode("utf-8"), degraded=result.status == "degraded",
                        )
                    else:
                        failure_code = result.warnings[0] if result.warnings else "ocr_engine_failed"
                        await self._finish(image, failure_code=failure_code)
            except AccountError:
                await self._finish(image, failure_code="ocr_access_revoked")
            except OcrError as error:
                if error.status != 403:
                    raise
                await self._finish(image, failure_code=error.code)
        finally:
            self._call, self._current = None, None
