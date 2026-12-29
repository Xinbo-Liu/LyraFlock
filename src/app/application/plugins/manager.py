"""管理实例内插件资源、操作回执与调用租约；授权由宿主端口提供，业务执行由插件持有。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from math import isfinite
from typing import Literal, get_args, get_type_hints
from uuid import uuid4

from jsonschema import Draft202012Validator
from referencing import Registry

from agent_contracts.foundation.exceptions import (
    await_owned_task,
    consume_detached_task_result,
    create_boundary_task,
    task_needs_observation,
)
from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.observability.execution_context import current_execution_correlation
from agent_contracts.plugins.management import PluginProbeOperation, parse_plugin_operation_id
from agent_contracts.plugins.models import (
    PLUGIN_CATALOG_MAX_PUBLIC_ITEMS,
    PLUGIN_RESULT_MAX_BYTES,
    PLUGIN_RUNTIME_MAX_CONTRIBUTIONS,
    PluginCallContext,
    PluginConfiguration,
    PluginFailure,
    PluginProbePort,
    PluginProbeResourcePort,
    PluginProbeSummary,
    PluginProviderPort,
    PluginResult,
    PluginRuntimePort,
    PluginStartupBudgetPort,
    PluginToolContribution,
)
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.tool_catalog import ToolCatalogError, ToolSpec
from app.application.plugins.presentation import plugin_capability_items
from app.application.tools.catalog import CompiledToolCatalog, check_local_schema_references, schema_errors
from app.application.tools.schema_worker import schema_issues
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from app.schemas.common import validate_safe_reference_text

type PluginAction = Literal["enable", "disable", "refresh"]
type PluginState = Literal["disabled", "starting", "ready", "draining", "failed"]

_PLUGIN_RESULT_STATUSES = frozenset(get_args(get_type_hints(PluginResult)["status"]))


def _idle_event() -> asyncio.Event:
    """初始没有租约，排空等待只观察插件调用而不等待整个会话任务退出。"""
    event = asyncio.Event()
    event.set()
    return event


class PluginUnavailable(PluginFailure):
    """仅携带稳定失败码，不向观察或控制回执泄露上游异常正文。"""


def _emit_plugin_failure(error: Exception, *, operation_id: str) -> None:
    """降级时记录原异常安全位置；已有固定回执码且无源异常时不重复记录。"""
    source = error.__cause__ if isinstance(error, PluginFailure) else error
    if source is None:
        return
    correlation = current_execution_correlation()
    emit_internal_failure(source, trace_id=correlation.trace_id if correlation is not None else create_trace_id(),
                          operation_id=operation_id, context={"failure_stage": "unhandled"})


@dataclass(frozen=True, slots=True)
class PluginOperation:
    """一次幂等管理操作的非秘密回执；调用方超时后按原 ID 查询。"""

    operation_id: str
    plugin_id: str
    action: PluginAction
    desired_revision: str
    state: Literal["pending", "running", "completed", "failed", "interrupted"] = "pending"
    phase: str = "queued"
    error_code: str | None = None


@dataclass(slots=True)
class _PluginEntry:
    """同一事件循环内的资源所有者；管理锁与准入锁分别保护转换和借用。"""

    configuration: PluginConfiguration
    state: PluginState = "disabled"
    runtime: PluginRuntimePort | None = None
    contributions: tuple[PluginToolContribution, ...] = ()
    catalog: CompiledToolCatalog | None = None
    active_revision: str | None = None
    error_code: str | None = None
    cleanup_pending: bool = False
    management_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    admission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    recovery_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retry_after: float = 0.0
    calls: set[asyncio.Task[PluginResult]] = field(default_factory=set)
    idle: asyncio.Event = field(default_factory=_idle_event)
    opening: asyncio.Task[PluginRuntimePort] | None = None
    closing: asyncio.Task[None] | None = None
    pending_operations: set[str] = field(default_factory=set)
    admission_epoch: int = 0
    policy_pending: bool = False
    probe_operation_id: str | None = None
    probe_opening: asyncio.Task[PluginProbeResourcePort] | None = None
    probe_resource: PluginProbeResourcePort | None = None
    probe_closing: asyncio.Task[None] | None = None


class PluginManager:
    """每插件仅持有一个活动资源；定义快照独立于资源寿命，不保留旧凭证世代。"""

    def __init__(self, providers: Iterable[PluginProviderPort], *, builtin_specs: tuple[ToolSpec, ...] = (),
                 drain_seconds: float = 30.0, cleanup_seconds: float = 5.0,
                 startup_seconds: float = 30.0,
                 reserved_plugin_ids: Mapping[str, str] | None = None,
                 operation_sink: Callable[[PluginOperation | PluginProbeOperation], None] | None = None,
                 configuration_changed: Callable[[PluginConfiguration], None] | None = None,
                 contribution_validator: Callable[[PluginToolContribution], None] | None = None,
                 catalog_validator: Callable[
                     [PluginConfiguration, tuple[PluginToolContribution, ...]], None
                 ] | None = None) -> None:
        """登记工厂和宿主保留工具，所有资源必须到显式 start 后才打开。"""
        self._providers: dict[str, PluginProviderPort] = {}
        for provider in providers:
            if provider.implementation_ref in self._providers:
                raise ValueError("plugin_provider_duplicate")
            self._providers[provider.implementation_ref] = provider
        if min(drain_seconds, cleanup_seconds, startup_seconds) <= 0:
            raise ValueError("plugin_lifecycle_budget_invalid")
        self._builtin_specs = builtin_specs
        self._reserved_plugin_ids = dict(reserved_plugin_ids or {})
        self._drain_seconds, self._cleanup_seconds, self._startup_seconds = (
            drain_seconds, cleanup_seconds, startup_seconds)
        self._entries: dict[str, _PluginEntry] = {}
        self._operations: dict[str, PluginOperation | PluginProbeOperation] = {}
        self._operation_tasks: dict[str, asyncio.Task[None]] = {}
        self._shutdown_task: asyncio.Task[None] | None = None
        self._catalog_lock = asyncio.Lock()
        self._closed = False
        self._operation_sink = operation_sink
        self._configuration_changed = configuration_changed
        self._contribution_validator = contribution_validator
        self._catalog_validator = catalog_validator
        self._state_observer: Callable[[], None] | None = None

    def set_state_observer(self, observer: Callable[[], None]) -> None:
        """接入宿主同步诊断投影；观察者不能改变生命周期或创建第二套状态。"""
        self._state_observer = observer
        self._notify_state()

    def _notify_state(self) -> None:
        """诊断输出失败保留安全定位，不回滚资源转换或泄露异常正文。"""
        if self._state_observer is not None:
            try:
                self._state_observer()
            except Exception as error:
                emit_internal_failure(error, trace_id=create_trace_id(), operation_id="plugin.state.publish",
                                      context={"failure_stage": "unhandled"})

    def validate(self, configuration: PluginConfiguration) -> None:
        """验证受信实现选择与单插件配置，不接触当前运行资源。"""
        reserved = self._reserved_plugin_ids.get(configuration.plugin_id)
        if reserved is not None and reserved != configuration.implementation_ref:
            raise PluginUnavailable("plugin_identity_reserved")
        provider = self._providers.get(configuration.implementation_ref)
        if provider is None:
            raise PluginUnavailable("plugin_implementation_unknown")
        provider.validate(configuration)

    def invalidate_admission(self, plugin_id: str) -> None:
        """已保存的新策略立即关闭旧准入；后续装配或回执失败也不能继续借出旧资源。"""
        entry = self._entries.get(plugin_id)
        if entry is not None:
            entry.policy_pending = True
            entry.admission_epoch += 1
            self._notify_state()

    def retain_unchanged_configuration(self, configuration: PluginConfiguration) -> bool:
        """只有实际资源与期望配置完全相同且无在途管理时，才恢复无需重建的准入。"""
        entry = self._entries.get(configuration.plugin_id)
        if (entry is None or entry.pending_operations or entry.cleanup_pending
                or entry.configuration.revision != configuration.revision
                or entry.state != ("ready" if configuration.enabled else "disabled")
                or configuration.enabled and (entry.runtime is None or entry.runtime.health_code is not None
                    or entry.active_revision != configuration.revision)):
            return False
        entry.configuration = configuration
        entry.policy_pending = False
        self._notify_state()
        return True

    async def start(self, configurations: Iterable[PluginConfiguration]) -> None:
        """初始化每个插件；普通配置或上游错误不使核心聊天退出。"""
        if self._closed:
            raise PluginUnavailable("plugin_management_unavailable")
        configurations = tuple(configurations)
        if self._entries or len({item.plugin_id for item in configurations}) != len(configurations):
            raise ValueError("plugin_initial_configuration_duplicate")
        for configuration in configurations:
            self._entries[configuration.plugin_id] = _PluginEntry(configuration)
        for configuration in configurations:
            if configuration.enabled:
                operation = self.submit("enable", configuration)
                await self.wait(operation.operation_id)
            else:
                try:
                    self.validate(configuration)
                    if self._configuration_changed is not None:
                        self._configuration_changed(configuration)
                except Exception as error:
                    _emit_plugin_failure(error, operation_id=f"plugin.validate.{configuration.plugin_id}")
                    entry = self._entry(configuration.plugin_id)
                    entry.state = "failed"
                    entry.error_code = (error.code if isinstance(error, PluginFailure)
                                        else "plugin_configuration_invalid")
                self._notify_state()

    def status(self, plugin_id: str | None = None) -> tuple[dict[str, object], ...]:
        """只返回身份、修订和稳定错误码，不公开配置、凭证或端点。"""
        selected = self._entries.items() if plugin_id is None else ((plugin_id, self._entry(plugin_id)),)
        return tuple({"plugin_id": identity, "implementation_ref": entry.configuration.implementation_ref,
                      "state": entry.state, "desired_revision": entry.configuration.revision,
                      "active_revision": entry.active_revision, "cleanup_pending": entry.cleanup_pending,
                      "management_pending": bool(entry.pending_operations) or entry.policy_pending,
                      "plugin_version": None if entry.runtime is None else entry.runtime.manifest.version,
                      "plugin_api_version": None if entry.runtime is None else entry.runtime.manifest.api_version,
                      "health_code": None if entry.runtime is None else entry.runtime.health_code,
                      "refresh_required": False if entry.runtime is None else entry.runtime.refresh_required,
                      "catalog_notifications": None if entry.runtime is None else entry.runtime.catalog_notifications,
                      "inflight": len(entry.calls), "error_code": entry.error_code,
                      "tools": [item.spec.tool_ref for item in entry.contributions]}
                     for identity, entry in sorted(selected))

    async def retry_idle_runtime(
        self, plugin_id: str, eligible: Callable[[tuple[PluginToolContribution, ...]], bool],
        *, authorize: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """在原配置上合并并发恢复请求，仅对空闲且明确允许重探的运行实例重新执行启动校验。"""
        entry = self._entries.get(plugin_id)
        if entry is None:
            return False
        async with entry.recovery_lock:
            clock = asyncio.get_running_loop().time
            epoch = entry.admission_epoch
            if (self._closed or not entry.configuration.enabled or entry.state != "ready"
                    or entry.active_revision != entry.configuration.revision or entry.runtime is None
                    or entry.runtime.health_code is not None or not entry.runtime.refresh_required
                    or entry.calls or entry.pending_operations or entry.cleanup_pending or entry.policy_pending
                    or entry.probe_operation_id or clock() < entry.retry_after or not eligible(entry.contributions)):
                return False
            if authorize is not None and not await authorize():
                return False
            if (self._closed or epoch != entry.admission_epoch or entry.state != "ready" or entry.policy_pending
                    or entry.calls or entry.pending_operations or entry.probe_operation_id):
                return False
            operation = self.submit("refresh", entry.configuration)
            try:
                await self.wait(operation.operation_id)
            finally:
                # 离线时避免浏览器轮询和并发图片任务反复打开同一服务。
                entry.retry_after = clock() + 10
            return True

    def snapshot(self) -> tuple[PluginToolContribution, ...]:
        """一次同步读取当前可用目录；调用方将授权投影后的合同保存到原任务轮。"""
        return tuple(item for _, entry in sorted(self._entries.items()) if entry.state == "ready"
                     and not self._closed and not entry.pending_operations and not entry.policy_pending
                     and entry.runtime is not None and entry.runtime.health_code is None
                     for item in entry.contributions)

    def display_names(self, plugin_ids: Iterable[str]) -> tuple[tuple[str, str], ...]:
        """同步读取所选贡献的清单名称；与 snapshot 连续调用期间不让出事件循环。"""
        return tuple((identity, entry.configuration.display_name or runtime.manifest.display_name or identity)
                     for identity in sorted(set(plugin_ids))
                     if (entry := self._entries.get(identity)) is not None
                     and (runtime := entry.runtime) is not None)

    def require_static_contract(self, expected: PluginToolContribution) -> None:
        """恢复前核对本进程已验证的静态合同；健康、准入和授权仍由 invoke 重新裁决。"""
        entry = self._entries.get(expected.plugin_id)
        if (expected.spec.parameter_validation.mode != "static" or entry is None
                or expected not in entry.contributions):
            raise PluginUnavailable("plugin_contract_changed")

    def configuration_revisions(self) -> tuple[tuple[str, str, str | None], ...]:
        """完整运行目录的修订元数据；关闭准入的资源仍保留其实际活动修订。"""
        return tuple((identity, entry.configuration.revision, entry.active_revision)
                     for identity, entry in sorted(self._entries.items()))

    def operation(self, operation_id: str) -> PluginOperation | PluginProbeOperation:
        """读取原管理操作；未知 ID 不触发任何重试。"""
        try:
            return self._operations[operation_id]
        except KeyError as error:
            raise PluginUnavailable("plugin_operation_unknown") from error

    def submit_probe(self, configuration: PluginConfiguration, *, operation_id: str, policy_revision: int,
                     requested_by: str, timeout_seconds: float) -> PluginProbeOperation:
        """受理独立元数据探测；同一操作 ID 只对应同一发起人、候选配置与持久修订。"""
        if self._closed:
            raise PluginUnavailable("plugin_management_unavailable")
        self.validate(configuration)
        provider = self._providers[configuration.implementation_ref]
        if not isinstance(provider, PluginProbePort):
            raise PluginUnavailable("plugin_probe_unsupported")
        budget = (provider.startup_timeout_seconds(configuration)
                  if isinstance(provider, PluginStartupBudgetPort) else timeout_seconds)
        if any(type(value) not in {int, float} or not isfinite(value) or not 0 < value <= 120
               for value in (timeout_seconds, budget)):
            raise PluginUnavailable("plugin_probe_budget_invalid")
        identity = parse_plugin_operation_id(operation_id)
        previous = self._operations.get(identity)
        if previous is not None:
            if (not isinstance(previous, PluginProbeOperation) or (previous.plugin_id, previous.desired_revision,
                    previous.policy_revision, previous.requested_by) != (configuration.plugin_id,
                    configuration.revision, policy_revision, requested_by)):
                raise PluginUnavailable("plugin_operation_conflict")
            return previous
        entry = self._entry(configuration.plugin_id)
        if entry.cleanup_pending or entry.probe_operation_id is not None:
            raise PluginUnavailable("plugin_probe_cleanup_pending" if entry.cleanup_pending else "plugin_probe_busy")
        operation = PluginProbeOperation(identity, configuration.plugin_id, configuration.revision,
                                         policy_revision, requested_by, datetime.now(UTC).isoformat())
        if self._operation_sink is not None:
            self._operation_sink(operation)
        self._operations[identity] = operation
        entry.probe_operation_id = identity
        deadline = asyncio.get_running_loop().time() + min(timeout_seconds, budget)
        try:
            self._operation_tasks[identity] = create_boundary_task(self._run_probe(operation, configuration,
                                                                                 provider, entry, deadline))
        except BaseException as scheduling_error:
            entry.probe_operation_id = None
            try:
                self._publish_operation(replace(operation, state="failed", error_code="plugin_probe_schedule_failed",
                                                completed_at=datetime.now(UTC).isoformat()))
            except BaseException as persistence_error:
                raise BaseExceptionGroup(
                    "PLUGIN_PROBE_SCHEDULE_FAILED", [scheduling_error, persistence_error],
                ) from None
            raise
        return operation

    async def _run_probe(self, operation: PluginProbeOperation, configuration: PluginConfiguration,
                         provider: PluginProbePort, entry: _PluginEntry, deadline: float) -> None:
        """管理锁、元数据读取与清理各自保留所有权；不改变活动目录或派发业务调用。"""
        locked = False
        summary: PluginProbeSummary | None = None
        failures: list[BaseException] = []
        phase = "queued"
        try:
            async with asyncio.timeout_at(deadline):
                await entry.management_lock.acquire()
                locked = True
                if self._closed or entry.cleanup_pending:
                    raise PluginUnavailable("plugin_probe_cleanup_pending")
                phase = "metadata"
                self._publish_operation(replace(operation, state="running", phase=phase))
                entry.probe_opening = create_boundary_task(provider.probe(configuration, deadline))
                entry.probe_opening.add_done_callback(consume_detached_task_result)
                entry.probe_resource = await asyncio.shield(entry.probe_opening)
                entry.probe_opening = None
                summary = entry.probe_resource.summary
                if type(summary) is not PluginProbeSummary:
                    raise PluginUnavailable("plugin_probe_summary_invalid")
        except BaseException as error:
            failures.append(error)
        finally:
            if locked:
                try:
                    phase = "cleanup"
                    self._publish_operation(replace(operation, state="running", phase=phase))
                except BaseException as error:
                    failures.append(error)
                try:
                    cleanup = create_boundary_task(self._close_probe(entry))
                    cleanup.add_done_callback(consume_detached_task_result)
                    await await_owned_task(cleanup)
                except BaseException as error:
                    entry.cleanup_pending = (entry.probe_opening is not None or entry.probe_resource is not None
                                             or entry.probe_closing is not None)
                    failures.append(error)
                finally:
                    entry.management_lock.release()
            entry.probe_operation_id = None
        if not failures:
            try:
                self._publish_operation(replace(operation, state="completed", phase="complete", summary=summary,
                                                completed_at=datetime.now(UTC).isoformat()))
            except BaseException as error:
                failures.append(error)
            else:
                return
        failure = failures[0] if len(failures) == 1 else BaseExceptionGroup("PLUGIN_PROBE_FAILED", failures)
        if entry.cleanup_pending:
            code = "plugin_probe_cleanup_pending"
        elif isinstance(failures[0], PluginFailure):
            code = failures[0].code
        else:
            code = "plugin_probe_deadline_exhausted" if isinstance(failures[0], TimeoutError) else "plugin_probe_failed"
        try:
            self._publish_operation(replace(operation, state="failed", phase=phase, error_code=code,
                                            completed_at=datetime.now(UTC).isoformat()))
        except BaseException as persistence_error:
            raise BaseExceptionGroup("PLUGIN_PROBE_RECEIPT_FAILED", [failure, persistence_error]) from None
        if isinstance(failure, Exception):
            _emit_plugin_failure(failure, operation_id=f"plugin.probe.{operation.operation_id}")
        else:
            raise failure

    def submit(self, action: PluginAction, configuration: PluginConfiguration, *,
               operation_id: str | None = None) -> PluginOperation:
        """立即登记幂等操作并后台执行；请求连接关闭不会取消资源转换。"""
        if self._closed or action not in {"enable", "disable", "refresh"}:
            raise PluginUnavailable("plugin_management_unavailable")
        desired = replace(configuration, enabled=action != "disable")
        identity = parse_plugin_operation_id("pluginop_" + uuid4().hex if operation_id is None else operation_id)
        revision = desired.revision
        previous = self._operations.get(identity)
        if previous is not None:
            if (not isinstance(previous, PluginOperation)
                    or (previous.action, previous.desired_revision) != (action, revision)):
                raise PluginUnavailable("plugin_operation_conflict")
            return previous
        operation = PluginOperation(identity, desired.plugin_id, action, revision)
        if self._operation_sink is not None:
            self._operation_sink(operation)
        self._operations[identity] = operation
        entry = self._entries.setdefault(desired.plugin_id, _PluginEntry(desired))
        validation_failure = None
        try:
            self.validate(desired)
        except Exception as error:
            _emit_plugin_failure(error, operation_id=f"plugin.validate.{operation.operation_id}")
            validation_failure = error.code if isinstance(error, PluginFailure) else "plugin_validate_failed"
        else:
            # 校验与屏障登记之间没有 await；受理成功后的调用不能抢在后台转换之前进入。
            entry.pending_operations.add(identity)
            entry.admission_epoch += 1
            self._notify_state()
        try:
            self._operation_tasks[identity] = create_boundary_task(
                self._apply(operation, desired, validation_failure, entry.admission_epoch))
        except BaseException as scheduling_error:
            try:
                self._progress(operation, state="failed", phase="queued", error_code="plugin_operation_schedule_failed")
            except BaseException as persistence_error:
                raise BaseExceptionGroup(
                    "PLUGIN_OPERATION_SCHEDULE_FAILED", [scheduling_error, persistence_error],
                ) from None
            finally:
                entry.pending_operations.discard(identity)
                self._notify_state()
            raise
        return operation

    async def wait(self, operation_id: str) -> PluginOperation | PluginProbeOperation:
        """等待管理任务结束并读取终态回执；等待者取消时退出本次等待，后台任务继续。

        已交付的任务从登记表移除；因等待者取消而未交付的结果留给后续等待或宿主关闭处理。
        """
        operation = self.operation(operation_id)
        task = self._operation_tasks.get(operation_id)
        if task is not None:
            delivered = True
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                delivered = not task_needs_observation(task, cancelled_is_failure=False)
                raise
            finally:
                if delivered and task.done() and self._operation_tasks.get(operation_id) is task:
                    del self._operation_tasks[operation_id]
        elif operation.state not in {"completed", "failed", "interrupted"}:
            raise PluginUnavailable("plugin_operation_not_scheduled")
        return self.operation(operation_id)

    def _entry(self, plugin_id: str) -> _PluginEntry:
        """拒绝未登记身份，不按名称猜测实现。"""
        try:
            return self._entries[plugin_id]
        except KeyError as error:
            raise PluginUnavailable("plugin_unknown") from error

    def _progress(self, operation: PluginOperation, *, state: Literal["running", "completed", "failed"],
                  phase: str, error_code: str | None = None) -> None:
        """进度落盘后发布；失败落盘受阻仍保留内存终态，回执不保存异常对象。"""
        updated = replace(operation, state=state, phase=phase, error_code=error_code)
        self._publish_operation(updated)

    def _publish_operation(self, updated: PluginOperation | PluginProbeOperation) -> None:
        """同一持久回执出口服务资源变更与元数据探测。"""
        try:
            if self._operation_sink is not None:
                self._operation_sink(updated)
        except BaseException:
            if updated.state == "failed":
                # 本进程保留已知失败；写入异常继续传播，内存终态不代表耐久回执已更新。
                self._operations[updated.operation_id] = updated
            raise
        self._operations[updated.operation_id] = updated
        self._notify_state()

    async def _apply(self, operation: PluginOperation, configuration: PluginConfiguration,
                     validation_failure: str | None, admission_epoch: int) -> None:
        """未捕获失败写入终态并保留原错误；每个操作只释放自己的准入屏障。"""
        try:
            await self._transition(operation, configuration, validation_failure)
            entry = self._entry(configuration.plugin_id)
            if self.operation(operation.operation_id).state == "completed" and entry.admission_epoch == admission_epoch:
                entry.policy_pending = False
        except BaseException as error:
            current = self.operation(operation.operation_id)
            assert isinstance(current, PluginOperation)
            if current.state != "failed":
                entry = self._entry(configuration.plugin_id)
                reason = "plugin_" + current.phase + "_failed"
                entry.state, entry.error_code = "failed", reason
                entry.cleanup_pending = (entry.runtime is not None or entry.opening is not None
                                         or entry.probe_resource is not None or entry.probe_opening is not None)
                try:
                    self._progress(current, state="failed", phase=current.phase, error_code=reason)
                except BaseException as persistence_error:
                    raise BaseExceptionGroup("PLUGIN_OPERATION_FAILED", [error, persistence_error]) from None
            raise
        finally:
            self._entry(configuration.plugin_id).pending_operations.discard(operation.operation_id)
            self._notify_state()

    async def _transition(self, operation: PluginOperation, configuration: PluginConfiguration,
                          validation_failure: str | None) -> None:
        """纯校验失败保留当前资源；关闭旧资源后失败则明确保持 failed。"""
        entry = self._entry(configuration.plugin_id)
        async with entry.management_lock:
            phase = "validate"
            try:
                self._progress(operation, state="running", phase=phase)
                if validation_failure is not None:
                    raise PluginUnavailable(validation_failure)
                # 配置权限与资源转换必须由同一插件锁串行发布，排队的新操作不能覆盖前一操作的候选目录。
                if self._configuration_changed is not None:
                    self._configuration_changed(configuration)
                async with entry.admission_lock:
                    entry.configuration = configuration
                    entry.state, entry.error_code = "draining", None
                phase = "drain"
                self._progress(operation, state="running", phase=phase)
                await self._close_entry(entry)
                if not configuration.enabled:
                    entry.state = "disabled"
                else:
                    phase = "start"
                    self._progress(operation, state="running", phase=phase)
                    entry.state = "starting"
                    self._notify_state()
                    provider = self._providers[configuration.implementation_ref]
                    budget = (provider.startup_timeout_seconds(configuration)
                              if isinstance(provider, PluginStartupBudgetPort) else self._startup_seconds)
                    if not isfinite(budget) or budget <= 0:
                        raise PluginUnavailable("plugin_start_budget_invalid")
                    deadline = asyncio.get_running_loop().time() + budget
                    opening_work = (provider.open_until(configuration, deadline)
                                    if isinstance(provider, PluginStartupBudgetPort) else provider.open(configuration))
                    entry.opening = create_boundary_task(opening_work)
                    done, _ = await asyncio.wait((entry.opening,), timeout=max(0.0,
                        deadline - asyncio.get_running_loop().time()))
                    if not done:
                        entry.opening.cancel()
                        entry.opening.add_done_callback(consume_detached_task_result)
                        entry.cleanup_pending = True
                        raise PluginUnavailable("plugin_start_cleanup_pending")
                    opening, entry.opening = entry.opening, None
                    runtime = opening.result()
                    # 接管返回资源后再验证目录，失败也必须由本管理器关闭该资源。
                    entry.runtime = runtime
                    phase = "catalog"
                    async with asyncio.timeout_at(deadline), self._catalog_lock:
                        catalog = self._validate_runtime(configuration, runtime)
                        await catalog.prepare()
                        if asyncio.get_running_loop().time() >= deadline:
                            raise TimeoutError
                        async with entry.admission_lock:
                            entry.contributions = runtime.contributions
                            entry.catalog = catalog
                            entry.active_revision = configuration.revision
                            entry.state = "ready"
                self._progress(operation, state="completed", phase="complete")
            except Exception as error:
                reason = error.code if isinstance(error, PluginFailure) else "plugin_" + phase + "_failed"
                _emit_plugin_failure(error, operation_id=f"plugin.{phase}.{operation.operation_id}")
                if phase != "validate" or entry.runtime is None:
                    entry.state, entry.error_code = "failed", reason
                    if entry.runtime is not None and not entry.cleanup_pending:
                        try:
                            await self._close_entry(entry)
                        except Exception as cleanup_error:
                            _emit_plugin_failure(cleanup_error, operation_id=f"plugin.cleanup.{operation.operation_id}")
                            entry.cleanup_pending = True
                self._progress(operation, state="failed", phase=phase, error_code=reason)

    def _validate_runtime(self, configuration: PluginConfiguration, runtime: PluginRuntimePort) -> CompiledToolCatalog:
        """复用工具编译器验证闭包，并拒绝跨插件覆盖或联网 Schema。"""
        if (runtime.manifest.plugin_id != configuration.plugin_id
                or runtime.manifest.implementation_ref != configuration.implementation_ref):
            raise PluginUnavailable("plugin_runtime_identity_mismatch")
        contributions = runtime.contributions
        if type(contributions) is not tuple or not contributions:
            raise PluginUnavailable("plugin_tools_empty")
        # 已接管但暂时关闭准入的目录仍占有工具身份，不能被另一插件趁管理排队期间覆盖。
        existing = tuple(item for identity, entry in self._entries.items()
                         if identity != configuration.plugin_id and entry.runtime is not None
                         for item in entry.contributions)
        combined = (*existing, *contributions)
        if (len(combined) > PLUGIN_RUNTIME_MAX_CONTRIBUTIONS
                or sum(len(item.operation_presentations) or 1 for item in combined) > PLUGIN_CATALOG_MAX_PUBLIC_ITEMS):
            raise PluginUnavailable("plugin_catalog_capacity_exceeded")
        catalog = CompiledToolCatalog((*self._builtin_specs, *(item.spec for item in combined)))
        for item in contributions:
            if item.plugin_id != configuration.plugin_id:
                raise PluginUnavailable("plugin_contribution_owner_mismatch")
            validate_safe_reference_text(item.result_contract_ref, "result_contract_ref")
            if self._contribution_validator is not None:
                try:
                    self._contribution_validator(item)
                except ValueError as error:
                    raise PluginUnavailable("plugin_authorization_contract_unregistered") from error
            # 插件展示数据在发布前执行与公开接口相同的安全检查，避免查询时整体失败。
            plugin_capability_items(item)
            schema = read_json_object(item.result_schema_json)
            Draft202012Validator.check_schema(schema)
            check_local_schema_references(schema)
        if self._catalog_validator is not None:
            self._catalog_validator(configuration, combined)
        return catalog

    async def _close_entry(self, entry: _PluginEntry) -> None:
        """独立尝试活动资源和探测资源的清理，任一失败仍保留其所有权。"""
        errors: list[BaseException] = []
        for close in (self._close_probe, self._close_runtime_entry):
            try:
                await close(entry)
            except BaseException as error:
                errors.append(error)
        entry.cleanup_pending = bool(errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("PLUGIN_ENTRY_CLEANUP_FAILED", errors)

    async def _close_probe(self, entry: _PluginEntry) -> None:
        """超时或关闭失败的探测不丢弃迟到资源，后续显式关闭可继续回收。"""
        if entry.probe_opening is not None:
            if not entry.probe_opening.done():
                entry.probe_opening.cancel()
            opened, _ = await asyncio.wait((entry.probe_opening,), timeout=self._cleanup_seconds)
            if not opened:
                entry.cleanup_pending = True
                raise PluginUnavailable("plugin_probe_cleanup_pending")
            opening, entry.probe_opening = entry.probe_opening, None
            if not opening.cancelled():
                try:
                    entry.probe_resource = opening.result()
                except Exception as error:
                    _emit_plugin_failure(error, operation_id=f"plugin.probe_cleanup.{entry.configuration.plugin_id}")
        if entry.probe_resource is not None:
            if entry.probe_closing is None:
                entry.probe_closing = create_boundary_task(entry.probe_resource.aclose())
                entry.probe_closing.add_done_callback(consume_detached_task_result)
            closed, _ = await asyncio.wait((entry.probe_closing,), timeout=self._cleanup_seconds)
            if not closed:
                entry.cleanup_pending = True
                raise PluginUnavailable("plugin_probe_cleanup_pending")
            closing, entry.probe_closing = entry.probe_closing, None
            closing.result()
            entry.probe_resource = None

    async def _close_runtime_entry(self, entry: _PluginEntry) -> None:
        """先排空再关闭；未能完成取消或释放时保留资源所有权并禁止替代启动。"""
        if entry.calls:
            try:
                await asyncio.wait_for(entry.idle.wait(), timeout=self._drain_seconds)
            except TimeoutError:
                for task in tuple(entry.calls):
                    task.cancel()
            try:
                await asyncio.wait_for(entry.idle.wait(), timeout=self._cleanup_seconds)
            except TimeoutError:
                entry.cleanup_pending = True
                raise PluginUnavailable("plugin_calls_cleanup_pending") from None
        if entry.opening is not None:
            opened, _ = await asyncio.wait((entry.opening,), timeout=self._cleanup_seconds)
            if not opened:
                entry.cleanup_pending = True
                raise PluginUnavailable("plugin_start_cleanup_pending")
            opening, entry.opening = entry.opening, None
            if not opening.cancelled():
                # 工厂负责释放尚未交付的中间资源。
                try:
                    entry.runtime = opening.result()
                except Exception as error:
                    _emit_plugin_failure(error, operation_id=f"plugin.start_cleanup.{entry.configuration.plugin_id}")
        if entry.runtime is not None:
            if entry.closing is None:
                entry.closing = create_boundary_task(entry.runtime.aclose())
                entry.closing.add_done_callback(consume_detached_task_result)
            closed, _ = await asyncio.wait((entry.closing,), timeout=self._cleanup_seconds)
            if not closed:
                entry.cleanup_pending = True
                raise PluginUnavailable("plugin_resource_cleanup_pending")
            closing, entry.closing = entry.closing, None
            closing.result()
        entry.runtime = None
        entry.contributions, entry.active_revision = (), None
        entry.catalog = None
        entry.cleanup_pending = False

    async def invoke(self, expected: PluginToolContribution, arguments_json: str, context: PluginCallContext,
                     *, authorize: Callable[[], Awaitable[bool]]) -> PluginResult:
        """权限查询不持准入锁；查询返回后在锁内复核屏障代次与活动合同，再登记调用租约。"""
        entry = self._entry(expected.plugin_id)
        epoch = entry.admission_epoch
        self._current_runtime(entry, expected, epoch)
        assert entry.catalog is not None
        actual = next(item for item in entry.contributions if item.spec.tool_ref == expected.spec.tool_ref)
        validation = expected.spec.parameter_validation.limited_by(actual.spec.parameter_validation)
        limits = expected.execution_limits
        if limits is not None and actual.execution_limits is not None:
            limits = limits.limited_by(actual.execution_limits)
        context = replace(context, parameter_validation=validation, execution_limits=limits,
            deadline_monotonic=(context.deadline_monotonic if limits is None else min(context.deadline_monotonic,
                asyncio.get_running_loop().time() + limits.call_timeout_seconds)))
        timer = asyncio.timeout_at(context.deadline_monotonic)
        try:
            async with timer:
                issues = (await entry.catalog.argument_issues(expected.spec.tool_ref, arguments_json)
                          if validation.mode == "static" else await schema_issues(expected.spec.parameters_json,
                            arguments_json, validation, require_object=True, reference=expected.spec.tool_ref))
                if issues:
                    raise PluginUnavailable("plugin_arguments_invalid")
                allowed = await authorize()
        except ToolCatalogError as error:
            raise PluginUnavailable("plugin_schema_unavailable") from error
        except TimeoutError:
            if timer.expired():
                raise PluginUnavailable("plugin_call_deadline_exhausted") from None
            raise
        async with entry.admission_lock:
            runtime = self._current_runtime(entry, expected, epoch)
            if not allowed:
                raise PluginUnavailable("plugin_authorization_denied")
            if asyncio.get_running_loop().time() >= context.deadline_monotonic:
                raise PluginUnavailable("plugin_call_deadline_exhausted")
            async def require_admission() -> None:
                """资源内部排队后再核对当前授权与保存屏障，不把租约当作永久发送许可。"""
                self._current_runtime(entry, expected, epoch)
                current_allowed = await authorize()
                self._current_runtime(entry, expected, epoch)
                if not current_allowed:
                    raise PluginUnavailable("plugin_authorization_denied")

            task = create_boundary_task(runtime.invoke(expected.spec.tool_ref, arguments_json,
                                                        replace(context, require_admission=require_admission)))
            entry.calls.add(task)
            entry.idle.clear()

            def release_call(completed: asyncio.Task[PluginResult]) -> None:
                """迟到实现仍归原资源所有者；实际终态才释放租约，不等待整个会话结束。"""
                consume_detached_task_result(completed)
                entry.calls.discard(completed)
                if not entry.calls:
                    entry.idle.set()

            task.add_done_callback(release_call)
        result_observed = False
        try:
            done, _ = await asyncio.wait((task,), timeout=max(0.0,
                context.deadline_monotonic - asyncio.get_running_loop().time()))
            if not done or task.cancelled():
                task.cancel()
                raise PluginUnavailable("plugin_call_outcome_unknown")
            result_observed = True
            result = task.result()
            self._validate_result(expected, result)
            if (result.status in {"success", "empty", "degraded"}
                    and asyncio.get_running_loop().time() >= context.deadline_monotonic):
                raise PluginUnavailable("plugin_call_outcome_unknown")
            return result
        except BaseException:
            if not task.done() and not task.cancelling():
                task.cancel()
            if not result_observed:
                def report_late_failure(completed: asyncio.Task[PluginResult]) -> None:
                    """记录无人接收的普通失败；脱离原调用者的迟到控制流不在回调中重新传播。"""
                    with suppress(BaseException):
                        if completed.cancelled():
                            return
                        failure = completed.exception()
                        if isinstance(failure, BaseExceptionGroup):
                            failure = failure.subgroup(Exception)
                        elif not isinstance(failure, Exception):
                            return
                        if failure is not None:
                            emit_internal_failure(failure, trace_id=context.trace_id,
                                operation_id=f"plugin.invoke.{context.call_id}", context={"failure_stage": "unhandled"})

                task.add_done_callback(report_late_failure)
            raise

    def _current_runtime(self, entry: _PluginEntry, expected: PluginToolContribution,
                         epoch: int) -> PluginRuntimePort:
        """同步检查当前准入与原合同；已跨过关闭屏障的授权查询不能重新获得租约。"""
        if (self._closed or entry.pending_operations or entry.policy_pending or entry.admission_epoch != epoch
                or entry.state != "ready" or entry.runtime is None):
            raise PluginUnavailable("plugin_not_ready")
        if entry.runtime.health_code is not None:
            raise PluginUnavailable("plugin_resource_unhealthy")
        actual = next((item for item in entry.contributions if item.spec.tool_ref == expected.spec.tool_ref), None)
        comparable = expected
        if (actual is not None and expected.spec.parameter_validation.mode == "isolated"
                and actual.spec.parameter_validation.mode == "isolated"
                and expected.spec.parameter_validation.version == actual.spec.parameter_validation.version
                and expected.spec.parameter_validation.dialect == actual.spec.parameter_validation.dialect
                and expected.execution_limits is not None and actual.execution_limits is not None):
            comparable = replace(expected, execution_limits=actual.execution_limits, spec=replace(expected.spec,
                description=actual.spec.description, parameter_validation=actual.spec.parameter_validation))
        if actual != comparable:
            raise PluginUnavailable("plugin_contract_changed")
        return entry.runtime

    @staticmethod
    def _validate_result(contribution: PluginToolContribution, result: PluginResult) -> None:
        """校验插件结果的基础字段、文本编码及原轮业务合同。"""
        if (not isinstance(result, PluginResult) or not isinstance(result.status, str)
                or result.status not in _PLUGIN_RESULT_STATUSES
                or not isinstance(result.text, str) or not isinstance(result.contract_ref, str)
                or not isinstance(result.preview_json, str)
                or (result.value_json is not None and not isinstance(result.value_json, str))
                or not isinstance(result.warnings, tuple)
                or any(not isinstance(warning, str) for warning in result.warnings)):
            raise PluginUnavailable("plugin_result_invalid")
        if result.contract_ref != contribution.result_contract_ref:
            raise PluginUnavailable("plugin_result_contract_mismatch")
        try:
            result.text.encode("utf-8")
            for warning in result.warnings:
                warning.encode("utf-8")
        except UnicodeEncodeError as error:
            raise PluginUnavailable("plugin_result_invalid") from error
        if result.value_json is None:
            if result.status in {"success", "empty"}:
                raise PluginUnavailable("plugin_result_missing")
            return
        try:
            if len(result.value_json.encode("utf-8")) > PLUGIN_RESULT_MAX_BYTES:
                raise PluginUnavailable("plugin_result_too_large")
            value = loads_strict_json(result.value_json)
            # 拒绝解码后无法以 UTF-8 保存的 Unicode 内容。
            dumps_canonical_json(value)
        except (ValueError, TypeError) as error:
            raise PluginUnavailable("plugin_result_invalid_json") from error
        validator = Draft202012Validator(read_json_object(contribution.result_schema_json), registry=Registry())
        try:
            invalid = next(schema_errors(contribution.spec.tool_ref, validator, value), None)
        except ToolCatalogError as error:
            raise PluginUnavailable("plugin_schema_unavailable") from error
        if invalid is not None:
            raise PluginUnavailable("plugin_result_schema_invalid")

    @property
    def has_deferred_cleanup(self) -> bool:
        """仅在关闭开始后报告仍持有的资源和清理任务，供宿主继续观察或重试。"""
        return self._closed and (
            self._shutdown_task is None or task_needs_observation(self._shutdown_task)
            or any(entry.cleanup_pending or entry.runtime is not None or entry.opening is not None
                   or entry.probe_resource is not None or entry.probe_opening is not None
                   for entry in self._entries.values())
        )

    async def aclose(self) -> None:
        """并发等待者共享同一关闭任务，取消等待者不取消该任务。

        当前关闭任务结束后才传播等待者取消。关闭失败交付后，后续显式调用可重试清理。
        """
        self._closed = True
        self._notify_state()
        shutdown = self._shutdown_task
        if shutdown is None:
            shutdown = self._shutdown_task = create_boundary_task(self._close_all())
            shutdown.add_done_callback(consume_detached_task_result)
        try:
            await await_owned_task(shutdown)
        except asyncio.CancelledError:
            if shutdown.cancelled() and self._shutdown_task is shutdown:
                self._shutdown_task = None
            raise
        except BaseException:
            if shutdown.done() and self._shutdown_task is shutdown:
                self._shutdown_task = None
            raise

    async def _close_all(self) -> None:
        """等待未交付的管理操作，逐一尝试资源清理，最后报告收集到的失败。

        接管的管理任务会从登记表移除；后续关闭重试不再等待或重复交付这些操作的结果。
        """
        operations = tuple(self._operation_tasks.items())
        if operations:
            await asyncio.wait(tuple(task for _identity, task in operations))
        errors: list[BaseException] = []
        for identity, task in operations:
            if self._operation_tasks.get(identity) is task:
                del self._operation_tasks[identity]
                try:
                    task.result()
                except BaseException as error:
                    errors.append(error)
        incomplete = False
        for entry in self._entries.values():
            async with entry.management_lock:
                async with entry.admission_lock:
                    entry.state = "draining"
                self._notify_state()
                try:
                    await self._close_entry(entry)
                    entry.state = "disabled"
                except BaseException as error:
                    entry.state, entry.cleanup_pending = "failed", True
                    if isinstance(error, Exception):
                        _emit_plugin_failure(error, operation_id=f"plugin.shutdown.{entry.configuration.plugin_id}")
                        incomplete = True
                    else:
                        errors.append(error)
                self._notify_state()
        if incomplete:
            errors.append(PluginUnavailable("plugin_shutdown_incomplete"))
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("PLUGIN_SHUTDOWN_FAILED", errors)
