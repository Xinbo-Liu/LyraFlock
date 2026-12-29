"""复用同一受管模型生命周期，通过中立端口执行完整原生模型轮次。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, Protocol

from agent_contracts.foundation.exceptions import (
    BoundaryControlFlowGroup,
    preserve_boundary_control_flow,
    resource_has_deferred_cleanup,
)
from agent_contracts.observability.diagnostics import DiagnosticEmitter
from agent_contracts.runtime.materials import MaterialDomain, MaterialIntegrationCheck
from agent_contracts.runtime.model_configuration import TEXT_CHECK_MAX_SECONDS, ModelGeneration, TextCheckResult
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_runtime.errors import ModelNotDispatched
from model_gateway.admission import ModelAdmissionTimeout, ModelAdmissionUnavailable, ModelResourceAdmission
from model_gateway.lifecycle import emit_model_lifecycle_failure
from model_gateway.native import NativeModelGateway
from model_gateway.providers.contracts import (
    ModelProviderCompiledContract,
    bind_generation_profile,
)
from model_gateway.providers.registry import (
    PreparedModelProviderPlan,
    build_model_provider,
)
from model_gateway.providers.text_check import check_text
from model_gateway.settings import ModelProviderRuntimeSettings
from safe_upstream import SafeUpstreamJsonClient

ReferenceFactory = Callable[[str], str]
MODEL_GATEWAY_REQUIRED_MATERIALS: Final[tuple[MaterialDomain, ...]] = (MaterialDomain.MODEL_SERVICE,)
__all__ = [
    "ConfiguredChatModelGateway",
    "MODEL_GATEWAY_REQUIRED_MATERIALS",
    "MaterialBlockedModelGateway",
    "ModelProviderRuntimeSettings",
    "build_model_gateway_runtime",
]


def _raise_lifecycle_failures(failures: list[BaseException], diagnostic_emitter: DiagnosticEmitter | None) -> None:
    """先传播原控制流并记录被替代的普通失败；纯普通失败仍保留在固定分组内。"""
    error = failures[0] if len(failures) == 1 else BaseExceptionGroup("MODEL_GATEWAY_LIFECYCLE_FAILED", failures)
    protected = preserve_boundary_control_flow(error, group=BoundaryControlFlowGroup.MODEL_PROVIDER)
    if protected is not None:
        emit_model_lifecycle_failure(diagnostic_emitter, error)
    raise protected if protected is not None else error


class MaterialGatePort(Protocol):
    """模型 Gateway 调用时所需的最小不可变材料判定端口。

    职责:
        对一个或多个材料域执行 all-of 准入判定。

    边界:
        不向模型 Gateway 暴露材料正文、来源路径、审批人、外部系统标识或运行配置。

    实现约束:
        判定必须来自进程启动时冻结的可信材料快照，重复检查不得触发外部 I/O。
    """

    def check(self, *required_domains: MaterialDomain) -> MaterialIntegrationCheck:
        """按 all-of 语义返回脱敏材料判定。

        参数:
            required_domains（MaterialDomain）表示本次真实模型调用必须同时准入的材料域。

        返回:
            MaterialIntegrationCheck: 只包含允许状态和稳定原因码的判定。
        """


class ConfiguredChatModelGateway:
    """在一个生命周期内管理原生模型调用。

    职责:
        任务调用消费真实工具合同，重检材料并调用同一受管提供方。

    边界:
        网关本身不解析提供方 HTTP 协议；协议编译、实际传输和任务输出校验各由所属实现负责。

    实现约束:
        任务缺少真实提供方时返回不可用，不产生固定代答。
    """

    def __init__(
        self,
        provider_plan: PreparedModelProviderPlan,
        new_ref: ReferenceFactory,
        material_gate: MaterialGatePort,
        diagnostic_emitter: DiagnosticEmitter | None = None,
        *,
        admission: ModelResourceAdmission | None = None,
    ) -> None:
        """冻结部署模型绑定、材料快照与已登记提供方。

        参数:
            provider_plan（PreparedModelProviderPlan）表示组合根一次性编译的日常模型提供方计划。
            new_ref（ReferenceFactory）表示生成脱敏引用的函数。
            material_gate（MaterialGatePort）表示启动期冻结的材料门禁。
            diagnostic_emitter（DiagnosticEmitter | None）表示模型生命周期、provider 与 HTTP 共用的可选
                安全诊断输出端。

        安全不变量:
            提供方只消费自身 prepared plan；调用方不能绕过注册包装器注入原始实现或替换已冻结的服务绑定。

        异常:
        ValueError: 启用的 provider plan 与当前材料门禁不一致时抛出，防止绕过唯一运行时工厂。
        """

        if (
            provider_plan.provider_enabled
            and not material_gate.check(
                *MODEL_GATEWAY_REQUIRED_MATERIALS,
            ).allowed
        ):
            raise ValueError("已配置模型 Gateway 不得绕过材料阻断装配")
        self._material_gate = material_gate
        self._diagnostic_emitter = diagnostic_emitter
        self._profile = provider_plan.compiled_profile
        self._new_ref = new_ref
        self._provider = build_model_provider(
            provider_plan,
            diagnostic_emitter,
        )
        self._admission = admission if admission is not None else ModelResourceAdmission()
        self._task_gateway = (
            NativeModelGateway(
                provider=self._provider,
                contract=provider_plan.compiled_contract,
                admission=self._admission,
                new_ref=new_ref,
                diagnostic_emitter=diagnostic_emitter,
            )
            if self._provider is not None and provider_plan.compiled_contract is not None
            else None
        )

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """原生模型端口只走真实提供方，未配置或材料阻断时明确返回不可用。"""
        if not self._material_gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS).allowed:
            raise ModelNotDispatched("task_model_material_blocked")
        if self._task_gateway is None:
            raise ModelNotDispatched("task_model_not_configured")
        return await self._task_gateway.generate_turn(request)

    async def check_text(self) -> TextCheckResult:
        """管理员发起的诊断与任务竞争同一许可，不在健康检查或后台自动执行。"""
        import asyncio

        profile = self._profile
        if profile is None or not self._material_gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS).allowed:
            raise ModelNotDispatched("task_model_not_configured")
        timeout = min(profile.timeout_seconds, TEXT_CHECK_MAX_SECONDS)
        try:
            async with (
                asyncio.timeout(timeout),
                self._admission.exclusive(resource_ref=profile.resource_ref, timeout_seconds=timeout),
                SafeUpstreamJsonClient() as client,
            ):
                return await check_text(profile, client, timeout=timeout)
        except (ModelAdmissionTimeout, ModelAdmissionUnavailable):
            return TextCheckResult.CAPACITY
        except TimeoutError:
            return TextCheckResult.DEADLINE

    def for_generation(self, generation: ModelGeneration | None) -> BoundChatModelGateway:
        """编译任务视图；客户端、生命周期和容量准入仍由当前实例唯一持有。"""
        if self._profile is None or self._provider is None:
            raise ValueError("模型服务尚未配置")
        profile = bind_generation_profile(self._profile, generation)
        contract = ModelProviderCompiledContract(profile.provider_ref, profile.model_config_ref, profile.resource_ref,
                                                 profile.timeout_seconds, profile.temperature)
        return BoundChatModelGateway(self._material_gate, NativeModelGateway(
            provider=self._provider, contract=contract, admission=self._admission, new_ref=self._new_ref,
            diagnostic_emitter=self._diagnostic_emitter, generation=generation))

    def validate_request(self, request: ModelRequest) -> None:
        """核完整多轮消息和工具定义容量，不占用模型许可。"""
        if self._task_gateway is not None:
            self._task_gateway.validate_request(request)

    @property
    def has_deferred_cleanup(self) -> bool:
        """向组合根转发唯一提供方的清理待办，不读取其私有状态。"""
        return resource_has_deferred_cleanup(self._provider)

    async def _close_provider(self) -> list[BaseException]:
        """关闭唯一受管提供方，保留原异常交由聚合层处理控制流。"""
        if self._provider is None:
            return []
        try:
            await self._provider.aclose()
        except BaseException as error:
            return [error]
        return []

    async def aclose(self) -> None:
        """关闭同一受管提供方，清理失败不覆盖已有取消或退出。"""
        await self._admission.begin_close()
        failures = await self._close_provider()
        if failures:
            _raise_lifecycle_failures(failures, self._diagnostic_emitter)

    async def astart(self) -> None:
        """在服务接收请求前复核材料，再触发具体 provider 的延迟资源创建与端口校验。

        异常:
            RuntimeError: 启动复核发现材料处于阻断状态时抛出；本次调用不会进入提供方的启动流程。
        """

        if self._provider is None:
            return
        if not self._material_gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS).allowed:
            raise RuntimeError("模型 provider 启动前材料门禁未准入")
        try:
            await self._provider.astart()
        except BaseException as error:
            await self._admission.begin_close()
            failures = [error, *await self._close_provider()]
        else:
            return
        _raise_lifecycle_failures(failures, self._diagnostic_emitter)


class BoundChatModelGateway:
    """任务级不可变调用视图，不拥有或关闭共享连接资源。"""

    def __init__(self, material_gate: MaterialGatePort, gateway: NativeModelGateway) -> None:
        """保留同一实例材料判定和任务生成参数。"""
        self._material_gate, self._gateway = material_gate, gateway

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """每次实际调用仍核验材料，不因受理时已通过而跳过。"""
        if not self._material_gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS).allowed:
            raise ModelNotDispatched("task_model_material_blocked")
        return await self._gateway.generate_turn(request)

    def validate_request(self, request: ModelRequest) -> None:
        """使用任务参数验证实际协议容量。"""
        self._gateway.validate_request(request)


class MaterialBlockedModelGateway:
    """材料未准入时使用的模型 Gateway 失败关闭实现。

    职责:
        对材料未准入的模型调用明确返回阻断，不创建任何运行资源。

    边界:
        不持有提供方、端点、模型标识或网络客户端。
    """

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """任务路径如实返回材料阻断，不生成固定答案或调用任何提供方。"""
        raise ModelNotDispatched("task_model_material_blocked")

    def validate_request(self, request: ModelRequest) -> None:
        """没有提供方或模型请求；下一步明确阻断，不能伪造一份实际输入合同。"""

    @staticmethod
    async def aclose() -> None:
        """材料阻断实现不持有运行资源。"""


def build_model_gateway_runtime(
    new_ref: ReferenceFactory,
    provider_plan: PreparedModelProviderPlan,
    *,
    material_gate: MaterialGatePort,
    diagnostic_emitter: DiagnosticEmitter | None = None,
    admission: ModelResourceAdmission | None = None,
) -> ConfiguredChatModelGateway | MaterialBlockedModelGateway:
    """通过唯一提供方注册表构造模型 Gateway。

    参数:
        new_ref（ReferenceFactory）表示脱敏引用生成函数。
        provider_plan（PreparedModelProviderPlan）表示组合根一次性纯编译并复用的日常模型 provider 计划。
        material_gate（MaterialGatePort）表示启动期冻结的模型材料判定端口。
        diagnostic_emitter（DiagnosticEmitter | None）表示可选统一诊断输出端，供模型与 HTTP 事件共享。

    返回:
        ConfiguredChatModelGateway | MaterialBlockedModelGateway: 未配置真实 provider 时任务明确不可用。
            已配置提供方但材料未准入时返回阻断 Gateway；只有材料允许时才创建注册表 provider。
    """

    material_check = material_gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS)
    if provider_plan.provider_enabled and not material_check.allowed:
        return MaterialBlockedModelGateway()
    return ConfiguredChatModelGateway(
        provider_plan,
        new_ref,
        material_gate,
        diagnostic_emitter,
        admission=admission,
    )
