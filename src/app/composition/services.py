"""装配本地会话与任务存储、请求治理、知识读取和模型端口，并接收插件任务绑定。

本模块集中装配本地会话服务所需的会话存储、会话窗口限制、任务执行、知识查询和模型网关运行时。
本模块在任务授权端口创建后取得现有插件管理器与任务工具工厂；插件资源由外层生命周期持有。
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.plugins.models import PluginToolContribution
from agent_contracts.runtime.materials import MaterialDomain
from agent_runtime.ports import ModelPort
from app.application.auth.task_identity_models import TaskWorkbenchIdentityPort
from app.application.collaboration.access import CollaborationAccess
from app.application.collaboration.planner import AutomaticPlanner
from app.application.collaboration.planning_model import PlanningModel
from app.application.collaboration.scheduler import CollaborationScheduler
from app.application.collaboration.service import CollaborationService
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import AsyncConversationStorePort, ConversationStoreBackend
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.application.conversation.service import ConversationService
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.application.material_integration import MaterialIntegrationGate
from app.application.model_configuration.service import ModelConfigurationService
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.directory import PluginDirectoryService
from app.application.plugins.manager import PluginManager
from app.application.readiness import ReadinessComponentPort, RuntimeReadinessPolicy, RuntimeReadinessService
from app.application.request_governance import (
    InMemoryRequestGovernanceStore,
    LocalRequestGovernanceConfig,
    LocalRequestGovernor,
)
from app.application.runtime_resources import AsyncClosePort
from app.application.tasks.attachment_tool import AttachmentTool
from app.application.tasks.authorization import TaskExecutionAuthorization, TaskKnowledgeAuthorization
from app.application.tasks.ports import TaskToolPort
from app.application.tasks.result_authorization import ExecutionResultReadAuthorization
from app.application.tasks.runner import model_capacity
from app.application.tasks.runtime import build_application_task_runtime
from app.application.tasks.service import TaskService
from app.application.tasks.upload_questions import UploadQuestionReceiptPort
from app.composition.attachment_reader import ConversationMediaReader
from app.composition.knowledge_tools import build_knowledge_task_tools
from app.composition.model_admission import build_model_resource_admission
from app.composition.model_profiles import RuntimeModelCompiler
from app.composition.plan import (
    ApplicationRuntimePlan,
    RuntimeStoragePlan,
)
from app.composition.tool_catalog import installed_user_tools
from app.infrastructure.agent_directory import PostgresAgentDirectory
from app.infrastructure.async_io import (
    BlockingIoRunnerPort,
    InlineBlockingIoRunner,
)
from app.infrastructure.collaboration_store import PostgresGroupRepository
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.domain_definitions import PostgresDefinitionDirectory
from app.infrastructure.memory_store_adapters import AsyncConversationStoreAdapter, AsyncRequestGovernanceStoreAdapter
from app.infrastructure.model_configuration import PostgresModelConfigurationStore
from app.infrastructure.model_registration import compile_model_bindings
from app.infrastructure.planning_store import PostgresPlanningJournal
from app.infrastructure.plugins.mcp.configuration import MCP_IMPLEMENTATION_REF
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.runtime_maintenance import PeriodicMaintenanceRuntime
from app.infrastructure.storage.governance import (
    BlockingArtifactPurgerAdapter,
    StorageMaintenanceService,
    StorageReadinessService,
    SystemArtifactPurger,
)
from app.infrastructure.storage.managed_artifacts import ManagedTemporaryArtifactPurger
from app.infrastructure.storage.recovery import instance_tombstone_ledger_path
from app.infrastructure.storage.recovery.journal import ConversationTombstoneJournal
from app.infrastructure.task_store.store import PostgresTaskStore
from app.observability.diagnostics import emit_diagnostic
from app.observability.readiness import ObservabilityReadinessComponent
from app.schemas.material_readiness import MaterialReadinessRegistry
from model_gateway.admission import ModelResourceAdmission
from model_gateway.providers.registry import PreparedModelProviderPlan
from model_gateway.runtime import build_model_gateway_runtime

type ArtifactPurgerFactory = Callable[[], tuple[SystemArtifactPurger, ...]]


@dataclass(frozen=True, slots=True)
class TaskToolBundle:
    """插件绑定交付既有管理器和工具工厂，资源生命周期由调用方持有。"""

    plugin_manager: PluginManager
    plugin_tool_factory: Callable[[PluginToolContribution], TaskToolPort]


type TaskToolFactory = Callable[[TaskKnowledgeAuthorization], TaskToolBundle]


@dataclass(frozen=True, slots=True)
class RuntimeStorageBundle:
    """组合根创建的存储端口、就绪组件和生命周期资源。

    字段:
        store（PostgresConversationStore）表示正式会话存储后端。
        readiness_components（tuple[ReadinessComponentPort, ...]）表示存储向公开 readiness 贡献的脱敏检查。
        runtime_resources（tuple[AsyncClosePort, ...]）表示 lifespan 必须启动并关闭的维护资源。
    """

    store: PostgresConversationStore
    readiness_components: tuple[ReadinessComponentPort, ...]
    runtime_resources: tuple[AsyncClosePort, ...]


@dataclass(frozen=True, slots=True)
class ConversationServices:
    """一同绑定和释放的服务。会话不持有协作调度器。"""

    conversation: ConversationService
    tasks: TaskService | None
    collaboration: CollaborationService | None


def build_conversation_services(
    *,
    plan: ApplicationRuntimePlan,
    store: ConversationStoreBackend | PostgresConversationStore | None = None,
    request_governor: LocalRequestGovernor | None = None,
    task_tool_factory: TaskToolFactory | None = None,
    model_gateway: ModelPort | None = None,
    model_provider_plans: tuple[PreparedModelProviderPlan, ...] | None = None,
    plugin_configuration: PluginConfigurationService | None = None,
    knowledge_runtime: KnowledgeConversationRuntime | None = None,
    task_identity_reader: CurrentKnowledgeAccessReaderPort | None = None,
    workbench_execution_identity: TaskWorkbenchIdentityPort | None = None,
    workbench_uploads: UploadQuestionReceiptPort | None = None,
    publication_committed: asyncio.Event | None = None,
    material_registry: MaterialReadinessRegistry,
    blocking_io_runner: BlockingIoRunnerPort | None = None,
    runtime_resources: list[AsyncClosePort],
) -> ConversationServices:
    """从无认证应用计划构造正式运行和本地业务工作台共用的会话服务。

    参数:
        plan（ApplicationRuntimePlan）表示会话、存储、上游和工具目录的唯一中立运行计划。
        store（ConversationStoreBackend | PostgresConversationStore | None）表示可注入会话存储；
            为空时按计划创建 PostgreSQL Store。
        request_governor（LocalRequestGovernor | None）供工作台协作复用前台准入限制。
        task_tool_factory（TaskToolFactory | None）表示以任务授权端口取得插件绑定的工厂；插件资源由调用方持有。
        model_gateway（ModelPort | None）表示可注入模型网关；为空时按已编译 provider 计划创建。
        model_provider_plans（tuple[PreparedModelProviderPlan, ...] | None）表示 lifespan 一次性编译的日常模型计划。
        knowledge_runtime（KnowledgeConversationRuntime | None）表示正式 lifespan 持有的知识查询与当前认证。
        task_identity_reader（CurrentKnowledgeAccessReaderPort | None）表示前台当前登录身份读取端口。
        workbench_execution_identity（TaskWorkbenchIdentityPort | None）表示工作台已受理任务的当前账户读取端口。
        workbench_uploads（UploadQuestionReceiptPort | None）从工作台回执解析提问选中的确切资料版本。
        publication_committed（asyncio.Event | None）供任务恢复器在活动版本改变后重新领取。
        material_registry（MaterialReadinessRegistry）表示正式与业务工作台共用的材料准入裁决快照。
        blocking_io_runner（BlockingIoRunnerPort | None）表示文件工作与同步 Store 适配共用的有界阻塞 I/O 端口；
            注入端口由调用方持有并负责关闭。
        runtime_resources（list[AsyncClosePort]）表示由外层 lifespan 逆序关闭的资源所有权列表。

    返回:
        ConversationServices 包含会话、任务和按工作台能力启用的协作服务。
    """

    if not isinstance(plan, ApplicationRuntimePlan):
        raise TypeError("会话运行装配必须接收 ApplicationRuntimePlan")
    if not isinstance(material_registry, MaterialReadinessRegistry):
        raise ValueError("会话组合根必须显式注入材料准入快照")
    references = UuidReferenceFactory()
    active_material_registry = material_registry
    if store is None:
        active_store: ConversationStoreBackend | PostgresConversationStore = build_application_conversation_store(
            plan.storage, application_root=plan.runtime_root, blocking_io_runner=blocking_io_runner
        )
    else:
        active_store = store
    active_blocking_io_runner = blocking_io_runner
    if active_blocking_io_runner is None:
        if not isinstance(active_store, InMemoryConversationStore):
            raise ValueError("PostgreSQL 会话服务必须由组合根注入共享的有界阻塞 I/O runner")
        active_blocking_io_runner = InlineBlockingIoRunner()
    active_async_store: AsyncConversationStorePort
    if isinstance(active_store, PostgresConversationStore):
        _register_runtime_resource(runtime_resources, active_store.database)
        _register_runtime_resource(runtime_resources, active_store)
        active_async_store = active_store
    else:
        active_async_store = AsyncConversationStoreAdapter(active_store, active_blocking_io_runner)
    if model_provider_plans is None:
        if any(item.credential_file for item in plan.upstreams.models):
            raise ValueError("配置模型凭证文件时必须由 lifespan 注入 model_provider_plans")
        model_provider_plans = compile_model_bindings(plan.upstreams.models, read_credentials=False)
    compilers: dict[str, RuntimeModelCompiler] = {}
    admissions: dict[str | None, ModelResourceAdmission] = {}
    gateways: list[ModelPort] = []
    for registered in model_provider_plans:
        profile = registered.compiled_profile
        resource = None if profile is None else profile.resource_ref
        admission = admissions.get(resource)
        if admission is None:
            admission = build_model_resource_admission(resource, plan.upstreams.model_resource_lock_directory,
                                                       max_concurrency=plan.upstreams.model_gateway_max_concurrency)
            admissions[resource] = admission
            _register_runtime_resource(runtime_resources, admission)
        gateway = model_gateway if model_gateway is not None and not gateways else build_model_gateway_runtime(
            references.new_ref, registered, material_gate=MaterialIntegrationGate(active_material_registry),
            diagnostic_emitter=emit_diagnostic, admission=admission)
        gateways.append(gateway)
        _register_runtime_resource(runtime_resources, gateway)
        if profile is not None:
            compiler = RuntimeModelCompiler(profile, gateway)
            compilers[compiler.description.model_ref] = compiler
    model_configuration = (ModelConfigurationService(PostgresModelConfigurationStore(active_store.database), compilers,
                                                      plugin_file=plan.plugin_configuration_file)
                           if isinstance(active_store, PostgresConversationStore)
                           and (compilers or model_gateway is None) else None)
    task_store = (
        PostgresTaskStore(active_store.database, message_writer=active_store.commit_task_message,
                          model_configuration=model_configuration, limits=plan.conversation.limits)
        if isinstance(active_store, PostgresConversationStore) else None
    )
    plugin_configuration = plugin_configuration or (
        PluginConfigurationService(PostgresPluginPolicyStore(active_store.database))
        if isinstance(active_store, PostgresConversationStore) else None
    )
    attachment_store = (
        PostgresAttachmentStore(active_store.database) if isinstance(active_store, PostgresConversationStore) else None
    )
    definitions = (
        PostgresDefinitionDirectory(active_store.database)
        if isinstance(active_store, PostgresConversationStore) and workbench_execution_identity is not None else None
    )
    agents = (PostgresAgentDirectory(active_store.database)
              if isinstance(active_store, PostgresConversationStore) and workbench_execution_identity is not None
              else None)
    task_authorization = TaskKnowledgeAuthorization(
        knowledge_runtime,
        agents=agents,
        authorize_attachment=attachment_store.authorize if attachment_store is not None else None,
        identity_reader=task_identity_reader,
        workbench_execution_identity=workbench_execution_identity,
        workbench_uploads=workbench_uploads,
        task_store=task_store,
    )
    plugin_manager = None
    plugin_tool_factory = None
    if task_tool_factory is not None:
        bundle = task_tool_factory(task_authorization)
        plugin_manager, plugin_tool_factory = bundle.plugin_manager, bundle.plugin_tool_factory
    task_service = None
    model_slots = model_capacity(plan.upstreams.model_gateway_max_concurrency)
    model_timeout = plan.upstreams.models[0].settings.timeout_seconds
    if task_store is not None:
        task_service = build_application_task_runtime(
            recovery_wake=publication_committed,
            definitions=definitions,
            store=task_store,
            model=gateways[0],
            runtime_configuration=plan.runtime_configuration,
            model_semaphore=model_slots,
            model_timeout_seconds=model_timeout,
            model_configuration=model_configuration,
            time_configuration=None if plugin_configuration is None else plugin_configuration.resolve_time,
            diagnostic_emitter=emit_diagnostic,
            authorization=task_authorization,
            execution_authorization=TaskExecutionAuthorization(task_authorization),
            round_admission=task_authorization,
            upload_observation=task_authorization,
            result_authorization=ExecutionResultReadAuthorization(task_authorization),
            display_timezone=plan.conversation.display_timezone,
            contributed_tools=(
                *build_knowledge_task_tools(knowledge_runtime, task_authorization),
                *(
                    (AttachmentTool(attachment_store, ConversationMediaReader(plugin_manager, plugin_configuration)),)
                    if attachment_store is not None
                    else ()
                ),
            ),
            plugin_manager=plugin_manager,
            plugin_tool_factory=plugin_tool_factory,
        )
        _register_runtime_resource(runtime_resources, task_service)
    conversation = ConversationService(
        # 停止新受理时，历史任务仍须通过上方的独立授权入口核对原版本及当前访问权。
        agent_directory=agents if plan.conversation.workbench_agents_enabled else None,
        definitions=definitions,
        attachment_store=attachment_store,
        store=active_async_store,
        references=references,
        limits=plan.conversation.limits,
        knowledge_runtime=knowledge_runtime,
        task_service=task_service,
        task_authorization=task_authorization,
        model_configuration=model_configuration,
        plugin_configuration=plugin_configuration,
        plugin_directory=(PluginDirectoryService(installed_user_tools(), task_service.tool_bindings,
                                                  plugin_manager, plugin_configuration,
                                                  integration_kinds={MCP_IMPLEMENTATION_REF: "mcp"})
                          if task_service is not None and plugin_configuration is not None else None),
    )
    collaboration = None
    if workbench_execution_identity is not None and conversation.parallel_limits()[0] > 0:
        if not isinstance(active_store, PostgresConversationStore) or task_service is None or request_governor is None:
            raise ValueError("工作台协作需要持久会话、任务服务和请求治理")
        repository = PostgresGroupRepository(active_store.database)
        scheduler = CollaborationScheduler(
            repository, conversation,
            MessageExecutionCoordinator(conversation, request_governor, plan.message_execution,
                                        actor_for=http_message_actor),
            workbench_execution_identity, tasks=task_service,
        )
        access = CollaborationAccess(conversation, task_service, task_authorization)
        # 与普通任务共用同一额度。规划只拿模型端口，不持有任务执行器。
        planner = AutomaticPlanner(
            PostgresPlanningJournal(active_store.database), access,
            PlanningModel(gateways[0], model_configuration, model_slots, model_timeout),
        )
        collaboration = CollaborationService(
            scheduler, repository, access, planner, mode=plan.conversation.workbench_collaboration_mode,
        )
        _register_runtime_resource(runtime_resources, scheduler)
    return ConversationServices(conversation, task_service, collaboration)


def build_application_conversation_store(
    storage: RuntimeStoragePlan, *, application_root: Path, blocking_io_runner: BlockingIoRunnerPort | None,
) -> PostgresConversationStore:
    """从窄存储计划构造当前会话 PostgreSQL，不读取完整 Settings。

    参数:
        storage（RuntimeStoragePlan）表示已冻结路径、代次和治理阈值的唯一存储计划。
        application_root（Path）表示固定实例根，用于绑定与维护一致的删除账本。

    返回:
        PostgresConversationStore: 绑定当前 Schema 与 authorization space 语义的持久化 Store。
    """

    if not isinstance(storage, RuntimeStoragePlan):
        raise TypeError("会话 PostgreSQL 装配必须接收 RuntimeStoragePlan")
    if blocking_io_runner is None:
        raise ValueError("会话存储需要外部治理账本的有界文件 I/O 端口")
    database = PostgresDatabase.from_secret(
        Path(storage.conversation_postgres_secret_file), domain="app_core",
        storage_generation=storage.storage_generation,
    )
    return PostgresConversationStore(
        database,
        storage_generation=storage.storage_generation,
        governance_policy=storage.governance_policy,
        local_postgres_volume=storage.local_postgres_volume,
        deletion_journal=ConversationTombstoneJournal(
            database, instance_tombstone_ledger_path(application_root),
            Path(storage.backup_key_file), blocking_io_runner,
        ),
    )


def build_application_storage_bundle(
    storage: RuntimeStoragePlan,
    blocking_io_runner: BlockingIoRunnerPort,
    artifact_purgers: Sequence[SystemArtifactPurger] = (),
    *,
    application_root: Path,
) -> RuntimeStorageBundle:
    """从窄存储计划装配 Store、维护资源与 readiness 组件。

    参数:
        storage（RuntimeStoragePlan）表示当前 PostgreSQL、备份密钥和维护阈值的中立计划。
        blocking_io_runner（BlockingIoRunnerPort）表示墓碑账本与受管产物文件操作共享的有界 I/O 端口。
        artifact_purgers（Sequence[SystemArtifactPurger]）表示组合根显式注入的受管产物清理器。
        application_root（Path）表示本地产物词法与真实路径归属校验使用的固定根目录。

    返回:
        RuntimeStorageBundle: 会话 Store、readiness 组件和维护生命周期资源的单一所有权组合。
    """

    if not isinstance(storage, RuntimeStoragePlan):
        raise TypeError("存储运行装配必须接收 RuntimeStoragePlan")
    store = build_application_conversation_store(
        storage,
        application_root=application_root,
        blocking_io_runner=blocking_io_runner,
    )
    policy = storage.governance_policy
    backup_dir = instance_tombstone_ledger_path(application_root).parent
    maintenance = StorageMaintenanceService(
        store,
        artifact_purgers=(
            BlockingArtifactPurgerAdapter(ManagedTemporaryArtifactPurger(
                backup_dir, retention_days=storage.managed_artifact_retention_days,
            ), blocking_io_runner),
            *artifact_purgers,
        ),
    )
    maintenance_runtime = PeriodicMaintenanceRuntime(
        maintenance,
        interval_seconds=policy.maintenance_interval_seconds,
    )
    readiness = StorageReadinessService(
        store,
        policy,
        maintenance=maintenance,
    )
    return RuntimeStorageBundle(
        store=store,
        readiness_components=(readiness,),
        runtime_resources=(store.database, store, maintenance_runtime),
    )


def build_application_readiness_service(
    plan: ApplicationRuntimePlan,
    material_registry: MaterialReadinessRegistry,
    *,
    required_material_domains: tuple[MaterialDomain, ...] = (),
    components: tuple[ReadinessComponentPort, ...] = (),
) -> RuntimeReadinessService:
    """从无认证运行计划装配统一 readiness 聚合服务。

    参数:
        plan（ApplicationRuntimePlan）表示 readiness 来源 CIDR 与运行组件所需配置的中立计划。
        material_registry（MaterialReadinessRegistry）表示本进程唯一材料准入快照。
        required_material_domains（tuple[MaterialDomain, ...]）表示实际 provider/adapter 声明的材料域闭集。
        components（tuple[ReadinessComponentPort, ...]）表示存储和可选上游等基础设施检查端口。

    返回:
        RuntimeReadinessService: 同时聚合观测、材料和运行组件状态的公开 readiness 服务。
    """

    if not isinstance(plan, ApplicationRuntimePlan):
        raise TypeError("readiness 装配必须接收 ApplicationRuntimePlan")
    if not isinstance(components, tuple):
        raise ValueError("readiness components 必须是不可变 tuple")
    return RuntimeReadinessService(
        RuntimeReadinessPolicy(
            required_material_domains=required_material_domains,
            direct_tls=plan.direct_tls,
        ),
        material_registry,
        components=(ObservabilityReadinessComponent(), *components),
    )


def build_application_request_governor(
    plan: ApplicationRuntimePlan, *, database: PostgresDatabase,
) -> LocalRequestGovernor:
    """让准入预算复用会话任务数据库池，运行时不创建第二套连接资源。"""
    if not isinstance(plan, ApplicationRuntimePlan):
        raise TypeError("请求治理装配必须接收 ApplicationRuntimePlan")
    return LocalRequestGovernor(plan.request_governance, store=PostgresRequestGovernanceStore(database))


def build_in_memory_request_governor(config: LocalRequestGovernanceConfig) -> LocalRequestGovernor:
    """构造测试与合同应用显式使用的进程内请求治理器。

    参数:
        config（LocalRequestGovernanceConfig）表示正式和测试治理器共享的中立业务限制。

    返回:
        LocalRequestGovernor: 绑定内存治理 Store 与无文件 I/O 执行边界的测试治理器。

    边界:
        本工厂不读取环境、不创建 PostgreSQL，也不由正式运行组合根调用。
    """

    if not isinstance(config, LocalRequestGovernanceConfig):
        raise TypeError("内存请求治理装配必须接收 LocalRequestGovernanceConfig")
    return LocalRequestGovernor(
        config,
        store=AsyncRequestGovernanceStoreAdapter(
            InMemoryRequestGovernanceStore(),
            InlineBlockingIoRunner(),
        ),
    )


def _register_runtime_resource(
    resources: list[AsyncClosePort],
    candidate: object,
) -> None:
    """把实现异步关闭端口的运行时对象登记给 lifespan。

    参数:
        resources（list[AsyncClosePort]）表示组合根收集的可关闭资源列表；调用方必须把同一列表交给
            lifespan，禁止构造后丢弃资源所有权。
        candidate（object）表示待检查的 adapter 或网关实例，只有实现异步关闭端口时才登记。

    返回:
        None: 原地更新资源列表，不创建第二份资源所有权。
    """

    if isinstance(candidate, AsyncClosePort) and not any(resource is candidate for resource in resources):
        resources.append(candidate)
