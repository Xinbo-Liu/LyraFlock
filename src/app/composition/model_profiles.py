"""把应用配置快照与模型网关衔接；实例策略不进入模型实现或 Agent 核心。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from agent_contracts.runtime.model_configuration import ModelGeneration, TaskModelBinding, TextCheckResult
from agent_runtime.ports import ModelPort
from app.application.material_integration import MaterialIntegrationGate
from app.application.model_configuration.service import (
    ModelConfigurationInvalid,
    ModelConfigurationService,
    ModelConfigurationUnavailable,
)
from app.infrastructure.app_schema import validate_current_schema
from app.infrastructure.model_configuration import PostgresModelConfigurationStore
from app.infrastructure.model_registration import (
    compile_model_bindings,
    describe_registered_model,
    registered_model_bindings,
)
from app.infrastructure.postgres import PostgresDatabase
from app.policies.material_readiness import load_default_material_readiness_registry
from app.settings.models import Settings
from model_gateway.providers.contracts import (
    CompiledModelProviderProfile,
    bind_generation_profile,
)
from model_gateway.runtime import (
    MODEL_GATEWAY_REQUIRED_MATERIALS,
    ConfiguredChatModelGateway,
    MaterialBlockedModelGateway,
)


class RuntimeModelCompiler:
    """共用当前实例的模型客户端，绑定时验证原服务和实际参数身份。"""

    def __init__(self, profile: CompiledModelProviderProfile, gateway: ModelPort | None = None) -> None:
        """绑定提供方编译计划；仅管理策略时可省略运行时网关。"""
        self.gateway = gateway
        self.profile = profile
        self.description = describe_registered_model(profile)

    @property
    def managed(self) -> bool:
        """能力来自提供方声明，不比较模型名称。"""
        return self.description.managed

    async def check_text(self) -> TextCheckResult:
        """只用登记时装配的真实模型网关进行检查。"""
        from agent_runtime.errors import ModelNotDispatched

        if not isinstance(self.gateway, ConfiguredChatModelGateway):
            raise ModelConfigurationUnavailable("模型运行环境未就绪")
        try:
            return await self.gateway.check_text()
        except ModelNotDispatched:
            raise ModelConfigurationUnavailable("模型运行材料未就绪") from None

    def require_selectable(self) -> None:
        """工作台使用实例装配结果，宿主命令复用正式材料准入。"""
        if self.gateway is None:
            gate = MaterialIntegrationGate(load_default_material_readiness_registry())
            if gate.check(*MODEL_GATEWAY_REQUIRED_MATERIALS).allowed:
                return
        elif not isinstance(self.gateway, MaterialBlockedModelGateway):
            return
        raise ModelConfigurationUnavailable("该模型的运行材料尚未就绪")

    def compile(self, generation: ModelGeneration | None, revision: int | None) -> TaskModelBinding:
        """冻结实际编译身份；凭据仍由部署绑定持有，不复制到任务记录。"""
        if self.managed and generation is None:
            raise ModelConfigurationInvalid("当前模型服务需要完整生成快照")
        try:
            contract = bind_generation_profile(self.profile, generation)
        except ValueError as error:
            raise ModelConfigurationInvalid("生成参数与当前模型服务容量不兼容") from error
        return TaskModelBinding(
            model_ref=self.description.model_ref,
            provider_ref=contract.provider_ref,
            model_config_ref=contract.model_config_ref,
            resource_ref=contract.resource_ref,
            timeout_seconds=contract.timeout_seconds,
            temperature=contract.temperature,
            revision=revision,
            generation=generation,
            tools=self.description.supports_tools,
            structured_output=bool(self.description.capabilities and self.description.capabilities.structured_output),
        )

    def bind(self, binding: TaskModelBinding) -> ModelPort:
        """部署服务改变时明确阻断恢复，不把原任务交给另一配置执行。"""
        try:
            current = self.compile(binding.generation, binding.revision)
        except ModelConfigurationInvalid as error:
            raise ModelConfigurationUnavailable("当前服务容量已不支持任务原有配置") from error
        if current != binding:
            raise ModelConfigurationUnavailable("任务模型服务绑定已改变，无法按原配置执行")
        if not isinstance(self.gateway, ConfiguredChatModelGateway):
            raise ModelConfigurationUnavailable("模型服务尚未就绪")
        return self.gateway.for_generation(binding.generation)


@asynccontextmanager
async def open_instance_model_configuration(
    settings: Settings, *, database: PostgresDatabase | None = None,
) -> AsyncIterator[ModelConfigurationService]:
    """管理入口在此连接上核验原表结构并管理策略，生命周期仅覆盖本次管理动作。"""
    plans = compile_model_bindings(registered_model_bindings(settings))
    compilers = tuple(
        RuntimeModelCompiler(plan.compiled_profile) for plan in plans if plan.compiled_profile is not None
    )
    if database is None:
        database = PostgresDatabase.from_secret(Path(settings.conversation_postgres_secret_file), domain="app_core",
                                                storage_generation=settings.storage_generation)
    try:
        await database.astart()
        await validate_current_schema(database, expected_storage_generation=settings.storage_generation)
        yield ModelConfigurationService(
            PostgresModelConfigurationStore(database), {c.description.model_ref: c for c in compilers},
            plugin_file=settings.plugin_configuration_file)
    finally:
        await database.aclose()
