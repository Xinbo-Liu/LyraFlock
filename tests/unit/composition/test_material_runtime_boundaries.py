"""材料门禁关键切片的负向、边界与失败关闭测试。

本模块验证材料 DTO、Readiness、通用异步生命周期及模型运行时在不可信输入、
对象身份漂移、材料快照变化和异步取消场景下保持失败关闭。测试只断言业务不变量，不依赖覆盖率实现细节。
"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Coroutine
from contextvars import Context
from typing import Any

import pytest

from agent_contracts.foundation.exceptions import (
    await_boundary_operation,
    create_boundary_task,
)
from agent_contracts.runtime.materials import (
    MaterialDomain,
    MaterialIntegrationCheck,
    MaterialIntegrationReason,
    MaterialIntegrationStatus,
    merge_material_domain_requirements,
    validate_material_domain_tuple,
)
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest
from agent_contracts.runtime.options import ImplementationOptions
from agent_runtime.errors import ModelNotDispatched
from app.application.material_integration import MaterialIntegrationGate
from app.application.readiness import (
    RuntimeReadinessPolicy,
    RuntimeReadinessService,
    _validate_component_check_refs,
)
from app.runtime_lifecycle import LifecycleTaskSupervisor
from app.schemas.health import (
    ReadinessCheck,
    ReadinessCheckStatus,
    ReadinessData,
    ReadinessStatus,
    aggregate_readiness_status,
)
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.registry import PreparedModelProviderPlan, prepare_model_provider_plan
from model_gateway.runtime import ConfiguredChatModelGateway
from model_gateway.settings import ModelProviderRuntimeSettings
from tests.negative_boundary_test_support import construct_untrusted as _construct_untrusted
from tests.unit.model_gateway.model_gateway_test_support import _material_gate, _material_registry


@pytest.mark.parametrize(
    ("value", "field_name", "allow_empty", "message"),
    [
        ((), "", True, "字段引用非法"),
        ([], "domains", True, "MaterialDomain tuple"),
        (("model_service",), "domains", True, "MaterialDomain tuple"),
        ((), "domains", False, "不得为空"),
        (
            (MaterialDomain.MODEL_SERVICE, MaterialDomain.MODEL_SERVICE),
            "domains",
            True,
            "不得包含重复",
        ),
    ],
)
def test_material_domain_tuple_rejects_noncanonical_inputs(
    value: object,
    field_name: str,
    allow_empty: bool,
    message: str,
) -> None:
    """材料域 all-of 输入必须具备安全字段名、不可变类型、唯一性与稳定顺序。"""

    with pytest.raises(ValueError, match=message):
        validate_material_domain_tuple(value, field_name, allow_empty=allow_empty)


def test_material_domain_tuple_validation_preserves_canonical_object_identity() -> None:
    """材料域校验只收窄类型，不得替换调用方已经冻结的 canonical 元组。"""

    domains = (MaterialDomain.MODEL_SERVICE,)

    assert validate_material_domain_tuple(domains, "domains", allow_empty=False) is domains


def test_material_contracts_reject_invalid_status_reason_and_required_domains() -> None:
    """材料判定不得接受伪造枚举或缺失必需域，合并入口也必须验证每个来源。"""

    with pytest.raises(ValueError, match="状态必须"):
        _construct_untrusted(
            MaterialIntegrationCheck,
            status="allowed",
            reason_code=MaterialIntegrationReason.ALLOWED,
            required_domains=(MaterialDomain.MODEL_SERVICE,),
            blocked_domains=(),
        )
    with pytest.raises(ValueError, match="原因必须"):
        _construct_untrusted(
            MaterialIntegrationCheck,
            status=MaterialIntegrationStatus.ALLOWED,
            reason_code="allowed",
            required_domains=(MaterialDomain.MODEL_SERVICE,),
            blocked_domains=(),
        )
    with pytest.raises(ValueError, match="必需域必须"):
        MaterialIntegrationCheck(
            status=MaterialIntegrationStatus.ALLOWED,
            reason_code=MaterialIntegrationReason.ALLOWED,
            required_domains=(),
            blocked_domains=(),
        )
    with pytest.raises(ValueError, match="MaterialDomain tuple"):
        merge_material_domain_requirements(("bad",))


def test_material_gate_rejects_untrusted_domains() -> None:
    """材料门禁只接受严格的材料域枚举。"""

    with pytest.raises(ValueError, match="只接受 MaterialDomain"):
        _material_gate(allowed=True).check("model_service")


class _ReadinessComponent:
    """声明与运行结果可独立配置的就绪组件替身。"""

    def __init__(self, refs: tuple[str, ...], checks: tuple[ReadinessCheck, ...] = ()) -> None:
        """保存组件声明的检查身份与运行期就绪检查。

        参数:
            refs（tuple[str, ...]）表示组件在构造期声明的检查身份闭集。
            checks（tuple[ReadinessCheck, ...]）表示组件在运行期返回的就绪检查集合。
        """

        self._refs = refs
        self._checks = checks

    @property
    def check_refs(self) -> tuple[str, ...]:
        """返回测试注入的构造期身份闭集。

        返回:
            tuple[str, ...]: 返回测试注入的构造期身份闭集。
        """

        return self._refs

    async def check_readiness(self) -> ReadinessData:
        """返回测试注入的运行期检查。

        返回:
            ReadinessData: 返回测试注入的运行期检查。
        """

        return ReadinessData(status=ReadinessStatus.READY, checks=self._checks)


def _readiness_check(
    ref: str,
    status: ReadinessCheckStatus = ReadinessCheckStatus.READY,
    *,
    required: bool = False,
) -> ReadinessCheck:
    """构造聚合分支测试使用的脱敏检查。

    参数:
        ref（str）表示就绪检查使用的稳定身份引用。
        status（ReadinessCheckStatus）表示合成就绪检查应报告的状态。
        required（bool）表示该就绪检查失败是否阻断总体 ready。

    返回:
        ReadinessCheck: 构造聚合分支测试使用的脱敏检查。
    """

    return ReadinessCheck(check_ref=ref, status=status, required=required, reason_code="CRITICAL_TEST")


@pytest.mark.parametrize("domains", [[], ("unknown",), (MaterialDomain.MODEL_SERVICE,) * 2])
def test_readiness_policy_rejects_noncanonical_material_domains(domains: object) -> None:
    """只接受由已登记且不重复的材料域组成的不可变配置。"""
    with pytest.raises(ValueError, match="required_material_domains"):
        _construct_untrusted(RuntimeReadinessPolicy, domains)


@pytest.mark.anyio
async def test_readiness_component_identity_is_immutable_before_and_after_probe() -> None:
    """组件身份必须是非空唯一 tuple，且运行结果不得替换构造期闭集。"""

    policy = RuntimeReadinessPolicy()
    with pytest.raises(ValueError, match="不可变 tuple"):
        _construct_untrusted(
            RuntimeReadinessService,
            policy,
            _material_registry(allowed=True),
            components=[],
        )
    invalid_refs: tuple[object, ...] = ([], (), ("storage", "storage"))
    for refs in invalid_refs:
        with pytest.raises(ValueError, match="组件"):
            invalid_component = _construct_untrusted(_ReadinessComponent, refs)
            _construct_untrusted(
                RuntimeReadinessService,
                policy,
                _material_registry(allowed=True),
                components=(invalid_component,),
            )

    component = _ReadinessComponent(("storage",), (_readiness_check("storage_drift"),))
    service = RuntimeReadinessService(
        policy,
        _material_registry(allowed=True),
        components=(component,),
    )
    with pytest.raises(ValueError, match="身份闭集不一致"):
        await service.check_readiness()


def test_readiness_aggregation_priority_and_component_declaration_boundaries() -> None:
    """状态按必需失败、可选降级、全部通过排序，组件声明保持非空与不可变。"""

    assert aggregate_readiness_status((_readiness_check("ready"),)) is ReadinessStatus.READY
    assert (
        aggregate_readiness_status((_readiness_check("optional", ReadinessCheckStatus.DEGRADED),))
        is ReadinessStatus.DEGRADED
    )
    assert (
        aggregate_readiness_status((_readiness_check("required", ReadinessCheckStatus.NOT_READY, required=True),))
        is ReadinessStatus.NOT_READY
    )
    with pytest.raises(ValueError, match="非空 check_refs tuple"):
        _validate_component_check_refs([])
    declared_refs = ("storage", "upstream")
    assert _validate_component_check_refs(declared_refs) is declared_refs


@pytest.mark.anyio
@pytest.mark.parametrize("wait_for_result", (False, True))
async def test_boundary_task_creation_failure_closes_untransferred_coroutine(wait_for_result: bool) -> None:
    """真实任务工厂拒绝接收时，直接创建与硬截止入口均释放包装和原协程，保留原失败。"""
    operation = asyncio.sleep(0)
    failure = RuntimeError("task-factory-rejected")
    rejected: list[Coroutine[Any, Any, Any]] = []

    def reject_task_creation(
        _loop: asyncio.AbstractEventLoop, coroutine: Coroutine[Any, Any, Any], context: Context | None = None,
    ) -> asyncio.Task[Any]:
        """记录被拒绝的协程，关闭责任仍由生产入口承担。"""
        rejected.append(coroutine)
        raise failure

    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    try:
        loop.set_task_factory(reject_task_creation)
        with pytest.raises(RuntimeError) as captured:
            if wait_for_result:
                await await_boundary_operation(
                    operation,
                    timeout_error=RuntimeError,
                    timeout_seconds=1,
                    timeout_reason="UNUSED",
                )
            else:
                create_boundary_task(operation)
    finally:
        loop.set_task_factory(original_factory)
    assert captured.value is failure and len(rejected) == 1
    for coroutine in (operation, *rejected):
        with pytest.raises(RuntimeError, match="cannot reuse already awaited coroutine"):
            await coroutine


@pytest.mark.anyio
async def test_late_start_cleanup_survives_task_factory_rejection(
    recwarn: pytest.WarningsRecorder,
) -> None:
    """补偿创建失败仍持有原启动；显式关闭重试后只释放一次迟到资源且不遗留未等待协程。"""
    release = asyncio.Event()
    start_entered = False
    started = False
    closed = 0
    rejected = 0

    class Resource:
        async def astart(self) -> None:
            nonlocal start_entered, started
            start_entered = True
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
            started = True

        async def aclose(self) -> None:
            nonlocal closed
            assert started
            closed += 1

    resource = Resource()
    supervisor = LifecycleTaskSupervisor()
    async def start() -> None:
        await supervisor.start(resource, timeout_seconds=0.001, timeout_reason="START_TIMEOUT")

    async def close() -> None:
        failures = await supervisor.observe_deferred_cleanup(
            timeout_seconds=0.1, timeout_reason="CLEANUP_TIMEOUT", failure_reason="CLEANUP_FAILED"
        )
        if failures:
            raise BaseExceptionGroup("cleanup failed", failures)

    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()

    def reject_compensation(
        event_loop: asyncio.AbstractEventLoop, operation: Coroutine[Any, Any, Any], context: Context | None = None,
    ) -> asyncio.Task[Any]:
        nonlocal rejected
        # 原启动已进入且尚未释放时，只会创建其迟到补偿任务。
        if start_entered and not release.is_set():
            rejected += 1
            raise RuntimeError("synthetic-task-factory-rejection")
        return asyncio.Task(operation, loop=event_loop, context=context)

    loop.set_task_factory(reject_compensation)
    try:
        with pytest.raises(RuntimeError):
            await start()
        assert supervisor.has_deferred_cleanup
        with pytest.raises(BaseExceptionGroup):
            await close()
        assert closed == 0
    finally:
        loop.set_task_factory(original_factory)
        release.set()
    await close()
    await close()
    assert started and closed == 1 and rejected >= 2
    gc.collect()
    assert not [warning for warning in recwarn if issubclass(warning.category, RuntimeWarning)]


@pytest.mark.anyio
async def test_adapter_operation_tracks_task_that_swallows_caller_cancellation() -> None:
    """调用方取消后仍存活的实现任务必须交还拥有者隔离，迟到结果不能回到原调用链。"""

    started = asyncio.Event()
    release = asyncio.Event()
    isolated: list[asyncio.Task[Any]] = []

    async def swallow_cancel() -> str:
        """模拟第三方吞掉第一次取消并等待显式释放。"""

        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return "late"

    caller = asyncio.create_task(
        await_boundary_operation(
            swallow_cancel(),
            timeout_error=RuntimeError,
            timeout_seconds=1,
            timeout_reason="UNUSED",
            isolated_task_callback=isolated.append,
        )
    )
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert len(isolated) == 1
    assert isolated[0].done() is False
    release.set()
    await isolated[0]


@pytest.mark.anyio
async def test_adapter_operation_does_not_isolate_task_already_finished_during_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待器被取消但实现任务已经完成时不得登记虚假的迟到调用隔离。"""

    original_wait = asyncio.wait

    async def finish_then_cancel(
        tasks: tuple[asyncio.Task[Any], ...],
        *,
        timeout: float,
    ) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
        """先等待实现完成，再模拟等待器自身收到取消。"""

        _ = timeout
        await original_wait(tasks)
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "wait", finish_then_cancel)
    isolated: list[asyncio.Task[Any]] = []
    with pytest.raises(asyncio.CancelledError):
        await await_boundary_operation(
            asyncio.sleep(0, result="done"),
            timeout_error=RuntimeError,
            timeout_seconds=1,
            timeout_reason="UNUSED",
            isolated_task_callback=isolated.append,
        )
    assert isolated == []


class _MutableModelMaterialGate:
    """允许构造后切换材料状态的模型运行时门禁替身。"""

    def __init__(self, *, allowed: bool) -> None:
        """初始化可在构造后切换模型材料准入状态的门禁替身。

        参数:
            allowed（bool）表示可变模型材料门禁当前应返回的准入结论。
        """

        self.allowed = allowed

    def check(self, *domains: MaterialDomain) -> MaterialIntegrationCheck:
        """按当前开关复用正式门禁生成完整材料判定。

        参数:
            domains（MaterialDomain）表示当前模型材料门禁要合并检查的材料域集合。

        返回:
            MaterialIntegrationCheck: 按当前开关复用正式门禁生成完整材料判定。
        """

        gate = MaterialIntegrationGate(_material_registry(allowed=self.allowed))
        return gate.check(*domains)


def _model_plan(*, enabled: bool) -> PreparedModelProviderPlan:
    """按 Ollama 配置构造原生任务计划，不依赖默认注册表的排列顺序。

    参数:
        enabled（bool）表示日常问答模型计划是否启用并绑定执行注册项。

    返回:
        PreparedModelProviderPlan: 显式绑定 Ollama 或保持关闭的原生任务计划。
    """

    if enabled:
        settings = ModelProviderRuntimeSettings(
            provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
            timeout_seconds=1,
            temperature=0.1,
            provider_options=ImplementationOptions.parse(
                "endpoint_url=http://model.invalid/api/chat;"
                "model_id=model_critical;allowed_hosts=model.invalid;"
                "allowed_ip_cidrs=192.0.2.0/24"
            ),
        )
    else:
        settings = ModelProviderRuntimeSettings(
            provider_ref="",
            timeout_seconds=1,
            temperature=0.1,
        )
    return prepare_model_provider_plan(
        settings,
        registry=DEFAULT_MODEL_PROVIDER_REGISTRY,
    )


def _model_request() -> ModelRequest:
    """构造不需要工具、只含目标文本的最小原生模型输入。"""

    return ModelRequest(
        trace_id="trace_critical",
        messages=(ModelMessage(role=MessageRole.USER, content_text="核对资料"),),
    )


@pytest.mark.anyio
async def test_configured_model_gateway_rechecks_material_before_task_step() -> None:
    """启动后材料失效必须在实际任务模型派发前拒绝，不沿用启动期结论。"""
    gate = _MutableModelMaterialGate(allowed=True)
    gateway = ConfiguredChatModelGateway(
        _model_plan(enabled=True),
        lambda prefix: f"{prefix}_critical",
        gate,
    )
    await gateway.astart()
    try:
        request = _model_request()
        gateway.validate_request(request)
        gate.allowed = False
        with pytest.raises(ModelNotDispatched, match="^task_model_material_blocked$"):
            await gateway.generate_turn(request)
    finally:
        await gateway.aclose()


@pytest.mark.anyio
async def test_disabled_model_gateway_lifecycle_keeps_tasks_unavailable() -> None:
    """关闭计划启停无外部资源，模型任务不能获得固定代答。"""
    disabled = ConfiguredChatModelGateway(
        _model_plan(enabled=False),
        lambda prefix: f"{prefix}_critical",
        _MutableModelMaterialGate(allowed=True),
    )
    await disabled.astart()
    with pytest.raises(ModelNotDispatched, match="^task_model_not_configured$"):
        await disabled.generate_turn(_model_request())
    await disabled.aclose()
