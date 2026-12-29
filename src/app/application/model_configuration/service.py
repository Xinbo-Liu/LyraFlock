"""实例配置的唯一读写和任务解析用例，不直接依赖数据库或模型实现。"""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Literal, Protocol

from agent_contracts.runtime.model_configuration import (
    MODEL_CONFIGURATION_MAX_REVISION,
    ModelGeneration,
    ModelRegistration,
    ReasoningMode,
    TaskModelBinding,
    TextCheckResult,
)
from agent_runtime.ports import ModelPort
from app.schemas.model_configuration import (
    ChatModelDirectory,
    ModelConfiguration,
    ModelConfigurationRevision,
    ModelProfileCatalog,
    ModelProfileSelection,
    RegisteredChatModel,
    TextModelCheck,
)


class ModelConfigurationConflict(ValueError):
    """配置修订已改变或档位已禁用，调用方须刷新选择。"""


class ModelConfigurationUnavailable(ValueError):
    """实例尚未初始化、提供方不支持档位或任务服务绑定已不兼容。"""


class ModelNotConfigured(ModelConfigurationUnavailable):
    """尚未配置或选定可用于新任务的默认模型。"""


class ModelConfigurationInvalid(ValueError):
    """生成参数与当前服务容量不兼容。"""


class ModelConfigurationStore(Protocol):
    """每个实例独立持久化完整策略修订。"""

    def admission(self, service: "ModelConfigurationService") -> AbstractAsyncContextManager[TaskModelBinding]:
        """持有跨库受理所需的模型选择直到业务提交。"""

    async def prepare(self, models: tuple[ModelRegistration, ...]) -> None:
        """显式准备部署已登记的模型。"""

    async def active(self) -> str | None:
        """读取实例受理新任务所用的模型。"""

    async def activate(self, model_ref: str, expected: str) -> None:
        """在预期模型仍生效时切换。"""

    async def latest(self, model_ref: str) -> ModelConfigurationRevision:
        """读取当前修订，缺失时明确失败。"""

    async def history(
        self, model_ref: str, *, before: int | None = None, limit: int = 20
    ) -> tuple[ModelConfigurationRevision, ...]:
        """按修订倒序分页，不做无界全量读取。"""

    async def get(self, model_ref: str, revision: int) -> ModelConfigurationRevision:
        """读取指定历史修订。"""

    async def append(self, model_ref: str, configuration: ModelConfiguration, *, expected_revision: int,
                     modified_by: str) -> ModelConfigurationRevision:
        """事务内比较当前修订并追加完整策略。"""


class TaskModelCompiler(Protocol):
    """组合根提供纯参数编译与共享模型视图，不让应用层依赖具体网关。"""

    @property
    def description(self) -> RegisteredChatModel:
        """部署登记的公开元数据。"""

    @property
    def managed(self) -> bool:
        """当前服务是否支持档位管理。"""

    async def check_text(self) -> TextCheckResult:
        """用本次服务启动的实际登记和运行容量处理一次合成请求。"""

    def require_selectable(self) -> None:
        """显式切换前检查部署的模型材料准入。"""

    def compile(self, generation: ModelGeneration | None, revision: int | None) -> TaskModelBinding:
        """验证参数及服务容量，返回脱敏绑定。"""

    def bind(self, binding: TaskModelBinding) -> ModelPort:
        """核对原配置身份后返回共享资源上的任务视图。"""


class TaskModelConfiguration(Protocol):
    """任务只依赖解析和绑定，不获得管理员写入能力。"""

    async def resolve(self, selection: ModelProfileSelection | None = None) -> TaskModelBinding:
        """受理时取得一次配置。"""
        ...

    def bind(self, binding: TaskModelBinding) -> ModelPort:
        """执行原任务快照。"""
        ...


class FrozenTaskModelConfiguration:
    """评测任务从受理制品继承同一快照，不读取实例数据库。"""

    def __init__(self, binding: TaskModelBinding, model: ModelPort) -> None:
        self._binding, self._model = binding, model

    async def resolve(self, selection: ModelProfileSelection | None = None) -> TaskModelBinding:
        """返回受理时封存的配置，拒绝在评测执行中重新选档。"""
        if selection is not None:
            raise ModelConfigurationConflict("本次评测已固定模型配置")
        return self._binding

    def bind(self, binding: TaskModelBinding) -> ModelPort:
        """仅为原快照提供已绑定模型，拒绝其他任务配置混入本次评测。"""
        if binding != self._binding:
            raise ModelConfigurationUnavailable("评测任务模型快照不一致")
        return self._model


class ModelConfigurationService:
    """管理入口共用同一用例；调用方在授权后传入实际修改主体。"""

    def __init__(self, store: ModelConfigurationStore, compilers: Mapping[str, TaskModelCompiler], *,
                 plugin_file: str = "") -> None:
        """按稳定登记引用索引实例实际装配的模型。"""
        self._store = store
        self._compilers = dict(compilers)
        self.plugin_file = plugin_file
        self._checks: dict[str, TextModelCheck] = {}

    def admission(self) -> AbstractAsyncContextManager[TaskModelBinding]:
        """跨库评测受理与任务事务共享同样的修订保护。"""
        return self._store.admission(self)

    def _compiler(self, model_ref: str) -> TaskModelCompiler:
        try:
            return self._compilers[model_ref]
        except KeyError:
            raise ModelConfigurationUnavailable("模型未登记或部署绑定已移除") from None

    def _require_managed(self, model_ref: str) -> TaskModelCompiler:
        compiler = self._compiler(model_ref)
        if not compiler.managed:
            raise ModelConfigurationUnavailable("该模型使用部署静态参数")
        return compiler

    async def prepare(self) -> ChatModelDirectory:
        """新增部署登记后由宿主显式准备；重复操作保留已有修订和默认选择。"""
        await self._store.prepare(tuple(compiler.description.initial_registration()
                                        for compiler in self._compilers.values()))
        return await self.directory()

    async def directory(self) -> ChatModelDirectory:
        """返回部署登记目录和唯一的新任务默认选择。"""
        active = await self._store.active() if self._compilers else None
        return ChatModelDirectory(models=tuple(
            item.description.model_copy(update={"last_text_check": self._checks.get(ref)})
            for ref, item in self._compilers.items()
        ), active_model_ref=active)

    async def check_text(self, model_ref: str) -> TextModelCheck:
        """检查结果跟随当前部署的生命周期，不改变默认模型、能力或档位。"""
        if model_ref not in self._compilers:
            raise ModelConfigurationInvalid("该模型未在当前实例中登记")
        result = await self._compilers[model_ref].check_text()
        check = TextModelCheck(result=result, checked_at=datetime.now(UTC))
        self._checks[model_ref] = check
        return check

    async def activate(self, model_ref: str, expected: str) -> ChatModelDirectory:
        """目标必须已装配且当前参数可编译；回执只描述本次提交的选择。"""
        self._compiler(model_ref).require_selectable()
        await self.resolve_for(model_ref, self._store.latest)
        result = ChatModelDirectory(models=tuple(item.description for item in self._compilers.values()),
                                    active_model_ref=model_ref)
        await self._store.activate(model_ref, expected)
        return result

    @staticmethod
    def _check_profiles(compiler: TaskModelCompiler, configuration: ModelConfiguration) -> None:
        """即使禁用档位也必须与登记能力相符，禁止保存或恢复其他服务的策略。"""
        capabilities = compiler.description.capabilities
        if capabilities is None or tuple(p.generation.mode for p in configuration.profiles) != capabilities.modes:
            raise ModelConfigurationInvalid("模型档位与当前部署能力不匹配，请检查模板及登记")
        for profile in configuration.profiles:
            try:
                capabilities.validate(profile.generation)
            except ValueError as error:
                raise ModelConfigurationInvalid(str(error)) from error

    async def current(self, model_ref: str) -> ModelConfigurationRevision:
        """管理员读取指定模型的完整策略。"""
        compiler = self._require_managed(model_ref)
        current = await self._store.latest(model_ref)
        self._check_profiles(compiler, current.configuration)
        return current

    async def catalog(self) -> ModelProfileCatalog:
        """普通成员只取得当前模型的可用档位及其不可混用的选择身份。"""
        if not self._compilers:
            return ModelProfileCatalog(available=False)
        ref = await self._store.active()
        if ref is None or ref not in self._compilers:
            return ModelProfileCatalog(available=False, model_ref=ref, chat="not_selected")
        description = self._compiler(ref).description
        chat: Literal["tools", "text"] = "tools" if description.supports_tools else "text"
        if not description.managed:
            return ModelProfileCatalog(available=False, model_ref=ref, chat=chat)
        current = await self.current(ref)
        return ModelProfileCatalog(available=True, model_ref=ref, revision=current.revision, chat=chat,
            default_mode=current.configuration.default_mode,
            profiles=tuple(profile for profile in current.configuration.profiles if profile.enabled))

    async def resolve(self, selection: ModelProfileSelection | None = None) -> TaskModelBinding:
        """解析当前默认模型；持久任务在写事务内调用相同的解析逻辑。"""
        ref = await self._store.active()
        if ref is None:
            raise ModelNotConfigured("实例尚未准备新任务默认模型")
        return await self.resolve_for(ref, self._store.latest, selection)

    async def resolve_for(self, model_ref: str, latest: Callable[[str], Awaitable[ModelConfigurationRevision]],
                          selection: ModelProfileSelection | None = None, *,
                          preferred: ReasoningMode | None = None) -> TaskModelBinding:
        """按读取事务选定的模型和修订冻结真实调用参数。"""
        compiler = self._compiler(model_ref)
        if selection is not None and selection.model_ref != model_ref:
            raise ModelConfigurationConflict("新任务默认模型已切换，请刷新选择")
        if not compiler.managed:
            if selection is not None:
                self._require_managed(model_ref)
            return compiler.compile(None, None)
        current = await latest(model_ref)
        self._check_profiles(compiler, current.configuration)
        if selection is not None and selection.revision != current.revision:
            raise ModelConfigurationConflict("模型配置已更新，请刷新档位选择")
        mode = current.configuration.default_mode if selection is None else selection.mode
        if selection is None and preferred is not None and any(
            item.enabled and item.generation.mode == preferred for item in current.configuration.profiles
        ):
            mode = preferred
        profile = next((item for item in current.configuration.profiles if item.generation.mode is mode), None)
        if profile is None:
            raise ModelConfigurationConflict("当前模型不支持所选思考模式，请刷新选择")
        if not profile.enabled:
            raise ModelConfigurationConflict("所选模型档位已停用，请重新选择")
        return compiler.compile(profile.generation, current.revision)

    def bind(self, binding: TaskModelBinding) -> ModelPort:
        """绑定已受理快照，不重读最新策略或检查当前启用状态。"""
        return self._compiler(binding.model_ref).bind(binding)

    async def update(self, model_ref: str, configuration: ModelConfiguration, *, expected_revision: int,
                     modified_by: str) -> ModelConfigurationRevision:
        """全部档位通过服务容量编译后一次性提交，不允许半份配置生效。"""
        compiler = self._require_managed(model_ref)
        self._check_profiles(compiler, configuration)
        if expected_revision >= MODEL_CONFIGURATION_MAX_REVISION:
            raise ModelConfigurationInvalid("模型配置修订无法继续递增")
        for profile in configuration.profiles:
            compiler.compile(profile.generation, expected_revision + 1)
        return await self._store.append(
            model_ref, configuration, expected_revision=expected_revision, modified_by=modified_by
        )

    async def history(self, model_ref: str, *, before: int | None = None) -> tuple[ModelConfigurationRevision, ...]:
        """管理修订历史仅提供有界分页。"""
        self._require_managed(model_ref)
        return await self._store.history(model_ref, before=before)

    async def restore(self, model_ref: str, target_revision: int, *, expected_revision: int,
                      modified_by: str) -> ModelConfigurationRevision:
        """按当前服务容量验证历史参数，并追加配置修订。"""
        self._require_managed(model_ref)
        target = await self._store.get(model_ref, target_revision)
        return await self.update(
            model_ref, target.configuration, expected_revision=expected_revision, modified_by=modified_by
        )
