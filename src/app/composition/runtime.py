"""在 FastAPI lifespan 内懒装配会话存储、请求治理、模型、业务插件、readiness 与维护任务，
全部启动成功后绑定延迟应用端口，并在失败或关闭时逆序释放已创建资源。

本模块是组合根的一部分：Uvicorn factory 只创建无文件副作用的延迟端口和本容器；FastAPI lifespan
调用 :meth:`RuntimeApplicationContainer.astart` 后，容器才创建文件 I/O runner 和异步数据库池，
核验 PostgreSQL 实例、代次及精确 Schema。所有启动资源和首轮维护成功后才原子绑定请求代理，
从而避免导入、OpenAPI 生成或 factory 构造阶段隐式创建目录和打开 PostgreSQL。

容器不提供“请求触发初始化”回退路径。未启动、启动失败或已经关闭时，所有延迟端口均失败关闭；
shutdown 会先解除端口绑定，再按资源所有权逆序关闭维护任务、上游客户端、模型与线程池。每个资源
内部可先执行优雅等待和取消安全 drain，容器以独立硬观察预算裁决超时，并继续持有越界关闭任务。
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Coroutine, Iterator
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from functools import partial
from typing import Any, ClassVar, Final, Literal, TypeVar

from agent_contracts.foundation.exceptions import await_boundary_operation, create_boundary_task, task_needs_observation
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from agent_contracts.knowledge.ports import KnowledgeActiveSourcesPort
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1
from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST
from agent_contracts.runtime.materials import merge_material_domain_requirements
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.agents.directory import AgentDirectoryPort
from app.application.auth.task_identity_models import TaskWorkbenchIdentityPort
from app.application.capabilities import CapabilityCatalogPort, CapabilityCatalogService, CapabilityContributionProvider
from app.application.collaboration.service import CollaborationService
from app.application.conversation.attachments import ConversationAttachments
from app.application.conversation.finalization import DurableMessageCommitReceipt
from app.application.conversation.idempotency import MessageExecutionSuccessOutcome, MessageSubmission
from app.application.conversation.recycle import ConversationRecycleService
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.application.model_configuration.service import ModelConfigurationService
from app.application.plugins.catalog import PluginCapabilityProvider, PluginReadiness
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.directory import PluginDirectoryService
from app.application.readiness import ReadinessServicePort
from app.application.request_governance import (
    LocalRequestGovernor,
    MessageRequestLease,
    RateLimitRejection,
)
from app.application.runtime_resources import AsyncClosePort, AsyncLifecyclePort
from app.application.tasks.authorization import TaskKnowledgeAuthorization
from app.application.tasks.upload_questions import UploadQuestionReceiptPort
from app.application.tasks.user import TaskUserUseCases
from app.composition.knowledge import KnowledgeRuntimeFactory, load_production_knowledge_dates_v1
from app.composition.plan import ApplicationRuntimePlan
from app.composition.plugins import ApplicationPluginRuntime
from app.composition.services import (
    ArtifactPurgerFactory,
    ConversationServices,
    TaskToolBundle,
    build_application_readiness_service,
    build_application_request_governor,
    build_application_storage_bundle,
    build_conversation_services,
)
from app.composition.tool_catalog import instance_tool_entries, supported_tool_catalog
from app.composition.upstream import (
    build_optional_upstream_readiness,
    load_runtime_upstream_profiles,
)
from app.composition.web import active_web_policy
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.tools.instance_snapshot import ToolSnapshotPublisher
from app.runtime_lifecycle import (
    HardLifecycleDeadlineExceeded,
    LifecycleTaskSupervisor,
    lifecycle_failure,
    preserve_lifecycle_control_flow,
)
from app.schemas.capabilities import CapabilityCatalogData
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationCitationsData,
    ConversationCreateData,
    ConversationDeleteData,
    ConversationDetailData,
    ConversationListData,
    ConversationMessageCreate,
    ConversationMessageData,
)
from app.schemas.feedback import FeedbackReference
from app.schemas.health import ReadinessData
from app.schemas.material_readiness import MaterialReadinessRegistry
from app.schemas.web import WebCapabilities
from app.schemas.window import ConversationCreateRequest
from model_gateway.runtime import MODEL_GATEWAY_REQUIRED_MATERIALS

type RuntimeLifecycleState = Literal["new", "starting", "ready", "failed", "closing", "closed"]
_T = TypeVar("_T")

_UNAVAILABLE_MESSAGE: Final[str] = "运行时依赖尚未完成 lifespan 装配"


class RuntimeDependencyUnavailableError(RuntimeError):
    """请求访问尚未就绪或已经解除绑定的运行依赖时抛出的内部错误。

    该异常只表示组合根生命周期不变量被破坏，不携带路径、PostgreSQL 错误、上游地址或 Secret。正常 ASGI
    服务器只会在 lifespan 成功让出后接收请求，因此生产请求不应观察到本异常。
    """


class _LazyRuntimeDelegate[DelegateT]:
    """集中实现运行时窄代理共用的单次绑定与失败关闭状态机。

    子类只公开自身业务端口，并提供稳定的重复绑定错误。构造、绑定和解除绑定均不创建资源；未绑定、
    启动失败、关闭中和已关闭状态统一由 :meth:`_require_delegate` 拒绝访问。
    """

    _duplicate_binding_message: ClassVar[str]

    def __init__(self) -> None:
        """创建无 I/O 副作用的未绑定代理。"""

        self._delegate: DelegateT | None = None

    def bind(self, delegate: DelegateT) -> None:
        """一次性绑定已由运行时容器完整启动并验证的正式端口。

        参数:
            delegate（_DelegateT）表示组合根完成启动和验证后提供的具体业务端口。

        异常:
            RuntimeError: 当前代理已绑定时抛出，禁止静默替换活动运行资源。
        """

        if self._delegate is not None:
            raise RuntimeError(self._duplicate_binding_message)
        self._validate_delegate(delegate)
        self._delegate = delegate

    def unbind(self) -> None:
        """在启动回滚或关闭前同步阻断新的端口委托。"""

        self._delegate = None

    def _validate_delegate(self, delegate: DelegateT) -> None:
        """允许特定代理在写入绑定状态前验证端口形状。

        参数:
            delegate（_DelegateT）表示尚未写入代理状态的候选具体端口。
        """

    def _require_delegate(self) -> DelegateT:
        """返回已绑定端口，缺失时不触发隐式初始化并稳定失败关闭。

        返回:
            _DelegateT: 已由组合根显式绑定且仍处于开放生命周期的具体端口。

        异常:
            RuntimeDependencyUnavailableError: 代理尚未绑定或已经解除绑定时抛出。
        """

        delegate = self._delegate
        if delegate is None:
            raise RuntimeDependencyUnavailableError(_UNAVAILABLE_MESSAGE)
        return delegate


class LazyConversationService(_LazyRuntimeDelegate[ConversationServices]):
    """在 lifespan 成功后才委托给正式 :class:`ConversationService` 的窄代理。

    职责:
        在 HTTP app 保持稳定引用的同时，仅把请求委托给 lifespan 已验证的正式会话服务。

    边界:
        本代理不创建后端，也不在首次请求时初始化资源。绑定和解除绑定只能由同一运行时容器调用。
    """

    _duplicate_binding_message = "会话运行时代理不得重复绑定"

    @property
    def model_configuration(self) -> ModelConfigurationService | None:
        """仅取得已启动实例的配置用例，不在首次请求创建资源。"""
        return self._require_delegate().conversation.model_configuration

    @property
    def plugin_configuration(self) -> PluginConfigurationService | None:
        """只提供当前已启动实例的策略用例，不在请求期间创建资源。"""
        return self._require_delegate().conversation.plugin_configuration

    @property
    def collaboration(self) -> CollaborationService | None:
        """运行容器提供独立工作台的协作入口。"""
        return self._require_delegate().collaboration

    async def web_capabilities(self, context: TrustedContext) -> WebCapabilities | None:
        """只从已装配的工作台实例读取当前检索选择。"""
        return await self._require_delegate().conversation.web_capabilities(context)

    def parallel_limits(self) -> tuple[int, int]:
        """仅工作台向已认证会话公开并行任务限制。"""
        return self._require_delegate().conversation.parallel_limits()

    def agent_tool_refs(self) -> set[str]:
        """仅在运行容器可用后取得实际内部工具。"""
        return self._require_delegate().conversation.agent_tool_refs()

    @property
    def agent_directory(self) -> AgentDirectoryPort | None:
        """转交运行容器已装配的私有智能体目录。"""
        return self._require_delegate().conversation.agent_directory

    @property
    def plugin_directory(self) -> PluginDirectoryService | None:
        """取得当前实例的授权目录投影，不读取插件秘密。"""
        return self._require_delegate().conversation.plugin_directory

    async def message_feedback(self, conversation_id: str, message_id: str, *,
                                trusted_context: TrustedContext) -> FeedbackReference:
        """仅委托已经启动的安全元数据用例，不创建或延迟初始化资源。"""
        return await self._require_delegate().conversation.message_feedback(
            conversation_id, message_id, trusted_context=trusted_context)

    @property
    def tasks(self) -> TaskUserUseCases:
        """只委托已经启动的统一任务用例，未绑定时失败关闭。"""
        return self._require_delegate().conversation.tasks

    @property
    def attachments(self) -> ConversationAttachments:
        """将附件访问委托给已绑定的会话服务，未绑定时拒绝读取。"""
        return self._require_delegate().conversation.attachments

    @property
    def recycle(self) -> ConversationRecycleService:
        """回收操作同样要求运行时已经完成当前结构与身份初始化。"""
        return self._require_delegate().conversation.recycle

    async def authorize_message_response(
        self, conversation_id: str, response: ConversationMessageData, *, trusted_context: TrustedContext
    ) -> None:
        """真实消息交付前委托当前来源授权；持久提交收据不能延续旧读取许可。"""
        await self._require_delegate().conversation.authorize_message_response(
            conversation_id, response, trusted_context=trusted_context
        )

    async def read_message_submission(
        self,
        conversation_id: str,
        idempotency_key_ref: str,
        *,
        trusted_context: TrustedContext,
    ) -> MessageSubmission | None:
        """将同一账号的原提交状态读取委托给已启动会话用例。"""
        return await self._require_delegate().conversation.read_message_submission(
            conversation_id,
            idempotency_key_ref,
            trusted_context=trusted_context,
        )

    async def get_conversation_citations(
        self,
        conversation_id: str,
        message_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationCitationsData:
        """沿用正式 lifespan 委托和本次主体，读取已经完整重新授权的公开引用。

        参数:
            conversation_id（str）表示当前授权分区内的会话引用。
            message_id（str）表示原知识消息引用。
            trusted_context（TrustedContext）表示当前会话认证后的请求上下文。

        返回:
            ConversationCitationsData: 本次重新授权通过、保留原身份与顺序的完整公开引用。
        """
        return await self._require_delegate().conversation.get_conversation_citations(
            conversation_id,
            message_id,
            trusted_context=trusted_context,
        )

    async def get_conversation_citation_sources(
        self, conversation_id: str, message_id: str, *, trusted_context: TrustedContext,
    ) -> tuple[ConversationCitationsData, dict[str, tuple[TaskSourceBinding, ...]]]:
        """延迟服务就绪后读取原引用及来源身份，不提前建立运行时。"""
        return await self._require_delegate().conversation.get_conversation_citation_sources(
            conversation_id, message_id, trusted_context=trusted_context)


    async def create_conversation(
        self,
        request: ConversationCreateRequest,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationCreateData:
        """委托创建 owner 限定的新会话。

        参数:
            request（ConversationCreateRequest）表示已通过 HTTP Schema 校验的会话请求。
            trusted_context（TrustedContext）表示入口认证并投影的来源绑定上下文。

        返回:
            ConversationCreateData: 不公开 owner 的新会话引用与上下文摘要。
        """

        return await self._require_delegate().conversation.create_conversation(
            request,
            trusted_context=trusted_context,
        )

    async def get_conversation(
        self,
        conversation_id: str,
        message_limit: int,
        before_message_id: str | None,
        *,
        trusted_context: TrustedContext,
        unavailable_placeholders: bool = False,
    ) -> ConversationDetailData:
        """委托读取 owner 限定的会话详情。

        参数:
            conversation_id（str）表示目标会话安全引用。
            message_limit（int）表示本次最多返回的消息数量。
            before_message_id（str | None）表示向更早消息翻页的可选游标。
            trusted_context（TrustedContext）表示当前会话的请求级授权空间快照。

        返回:
            ConversationDetailData: owner 可见的会话与消息窗口。
        """

        return await self._require_delegate().conversation.get_conversation(
            conversation_id,
            message_limit,
            before_message_id,
            trusted_context=trusted_context,
            unavailable_placeholders=unavailable_placeholders,
        )

    async def list_conversations(
        self,
        limit: int,
        before_conversation_id: str | None,
        *,
        trusted_context: TrustedContext,
        include_preview: bool = True,
    ) -> ConversationListData:
        """委托读取 owner 限定的会话列表。

        参数:
            limit（int）表示最多返回的会话摘要数量。
            before_conversation_id（str | None）表示读取更早会话摘要的可选游标。
            trusted_context（TrustedContext）表示当前会话的请求级授权空间快照。
            include_preview（bool）表示是否交付受保护的消息预览；关闭时委托安全导航读取。

        返回:
            ConversationListData: 按更新时间倒序的 owner 可见摘要窗口。
        """

        return await self._require_delegate().conversation.list_conversations(
            limit,
            before_conversation_id,
            trusted_context=trusted_context,
            include_preview=include_preview,
        )

    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationDeleteData:
        """委托执行 owner 限定的会话软删除。

        参数:
            conversation_id（str）表示目标会话安全引用。
            trusted_context（TrustedContext）表示入口认证并投影的来源绑定上下文。

        返回:
            ConversationDeleteData: 幂等删除结果与服务端删除时间。
        """

        return await self._require_delegate().conversation.delete_conversation(
            conversation_id,
            trusted_context=trusted_context,
        )

    async def prepare_message_execution(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> TrustedContext:
        """委托解析一次可信上下文并完成消息执行前可见性检查。

        参数:
            conversation_id（str）表示消息执行前必须校验 owner 可见性的会话引用。
            trusted_context（TrustedContext）表示路由已构造、供消息请求复用的可信上下文。

        返回:
            TrustedContext: 消息受理、限流、幂等与回执提交共用的请求级可信上下文。
        """

        return await self._require_delegate().conversation.prepare_message_execution(
            conversation_id,
            trusted_context=trusted_context,
        )

    async def try_replay_completed_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationMessageData | None:
        """委托只读回放已完成的消息幂等终态。

        参数:
            conversation_id（str）表示 owner 限定的会话引用。
            request（ConversationMessageCreate）表示带可选幂等引用的规范消息请求。
            trusted_context（TrustedContext）表示本请求唯一解析的可信主体与 Scope 快照。

        返回:
            ConversationMessageData | None: 命中完成终态时返回原响应，否则返回 ``None``。
        """

        return await self._require_delegate().conversation.try_replay_completed_message(
            conversation_id,
            request,
            trusted_context=trusted_context,
        )

    async def heartbeat_message_execution(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
    ) -> bool:
        """委托按 execution ref 续期消息幂等执行权。

        参数:
            conversation_id（str）表示 owner 限定的会话引用。
            request（ConversationMessageCreate）表示定位幂等记录的原始规范请求。
            trusted_context（TrustedContext）表示当前执行冻结的可信主体快照。
            execution_ref（str）表示请求租约与幂等 CAS 共同绑定的执行引用。

        返回:
            bool: 当前 execution 仍拥有提交权且续期成功时为 ``True``。
        """

        return await self._require_delegate().conversation.heartbeat_message_execution(
            conversation_id,
            request,
            trusted_context=trusted_context,
            execution_ref=execution_ref,
        )

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """委托在当前租约与可信上下文下执行消息链路。

        参数:
            conversation_id（str）表示 owner 限定的目标会话引用。
            request（ConversationMessageCreate）表示用户消息、页面线索和可选幂等引用。
            trace_id（str）表示贯穿本次执行的服务端请求关联标识。
            trusted_context（TrustedContext）表示协调器准备、供消息受理与回执提交复用的请求级可信上下文。
            execution_ref（str）表示请求治理租约生成且旧执行提交时必须通过 CAS 的非空唯一引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示可选的
                内部成功裁决回调，供请求生命周期区分新提交、重放或接管。
            commit_receipt（DurableMessageCommitReceipt | None）表示可选的请求内 final transaction 收据。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示入口已形成的原始双时钟截止，不在代理重置。

        返回:
            ConversationMessageData: 原子提交的任务受理回执或原幂等回执。
        """

        return await self._require_delegate().conversation.send_message(
            conversation_id,
            request,
            trace_id,
            trusted_context=trusted_context,
            execution_ref=execution_ref,
            report_execution_outcome=report_execution_outcome,
            commit_receipt=commit_receipt,
            caller_deadline=caller_deadline,
        )


class LazyRequestGovernor(_LazyRuntimeDelegate[LocalRequestGovernor]):
    """在 lifespan 完成 PostgreSQL 治理表身份核验后才委托的请求治理代理。

    职责:
        在启动成功后转发异步账号限流与租约请求。

    边界:
        不创建治理表、不打开 PostgreSQL，也不在首次请求时装配后端。
    """

    _duplicate_binding_message = "请求治理运行时代理不得重复绑定"

    async def acquire_message_send(
        self,
        *,
        account_key: str,
        conversation_id: str,
    ) -> MessageRequestLease | RateLimitRejection:
        """委托执行频率裁决和并发租约占用。

        参数:
            account_key（str）表示服务端为认证主体生成的稳定限流键。
            conversation_id（str）表示包含 owner 摘要的稳定会话治理键。

        返回:
            MessageRequestLease | RateLimitRejection: 成功租约或脱敏限流结果。
        """

        return await self._require_delegate().acquire_message_send(
            account_key=account_key,
            conversation_id=conversation_id,
        )

    async def release_message_send(self, lease_id: str) -> None:
        """委托幂等释放请求租约。

        参数:
            lease_id（str）表示需要同时释放全局与会话槽位的唯一租约引用。
        """

        await self._require_delegate().release_message_send(lease_id)

    async def renew_message_send(self, lease_id: str) -> bool:
        """委托续期请求治理租约。

        参数:
            lease_id（str）表示当前执行声称持有的唯一请求租约引用。

        返回:
            bool: 全局与会话两个槽位仍归当前执行并成功续期时为 ``True``。
        """

        return await self._require_delegate().renew_message_send(lease_id)


class LazyReadinessService(_LazyRuntimeDelegate[ReadinessServicePort]):
    """只在所有必需运行资源启动成功后绑定的 readiness 代理。"""

    _duplicate_binding_message = "readiness 运行时代理不得重复绑定"

    async def check_readiness(self) -> ReadinessData:
        """委托执行脱敏 readiness 检查，禁止未启动时按默认 ready 返回。

        返回:
            ReadinessData: 已绑定运行时组件聚合出的脱敏就绪数据。

        异常:
            RuntimeDependencyUnavailableError: lifespan 尚未完成绑定或已经解除绑定时抛出。
        """

        return await self._require_delegate().check_readiness()


class LazyCapabilityCatalogService(_LazyRuntimeDelegate[CapabilityCatalogPort]):
    """只在完整运行资源启动成功后绑定的同步无 I/O 能力目录代理。

    职责:
        为能力查询路由保留稳定端口引用，并在 lifespan 原子开放阶段绑定由基座能力、资料查询状态
        和插件能力贡献组成的目录；公开内容按请求可信权限生成。

    边界:
        构造、绑定、解除绑定和读取都不执行文件、数据库、模型、adapter 或网络 I/O；未启动、启动回滚
        和 shutdown 后统一失败关闭，不提供请求触发初始化路径。
    """

    _duplicate_binding_message = "能力目录运行时代理不得重复绑定"

    def _validate_delegate(self, delegate: CapabilityCatalogPort) -> None:
        """绑定前核验公开目录消费者所需的同步读取方法。

        参数:
            delegate（CapabilityCatalogPort）表示待绑定的同步能力目录端口。

        异常:
            ValueError: 端口缺失目录读取方法时抛出。
        """

        if not callable(getattr(delegate, "get_catalog", None)):
            raise ValueError("能力目录运行时代理只接受完整 CapabilityCatalogPort")

    def get_catalog(self, trusted_context: TrustedContext) -> CapabilityCatalogData:
        """同步读取按请求可信权限裁剪的能力目录。

        参数:
            trusted_context（TrustedContext）表示请求级有效 Scope 与可见工具闭集。

        返回:
            CapabilityCatalogData: 与当前运行计划一致的公开能力目录。
        """

        return self._require_delegate().get_catalog(trusted_context)


class RuntimeApplicationContainer:
    """拥有正式运行依赖装配、启动门禁和逆序关闭的单一 lifespan 容器。

    职责:
        在单一 lifespan 内按所有权顺序装配、启动、绑定并逆序关闭正式运行依赖。

    边界:
        factory 构造阶段只保存配置和延迟代理，不创建目录、线程池、PostgreSQL 或上游连接。

    生命周期不变量:
        - 构造阶段只保存不可变配置和未绑定代理；不创建目录、PostgreSQL、线程池或连接池。
        - PostgreSQL 会话实例、代次和精确目录仅在 ``astart`` 启动池后核验，运行身份没有 DDL 权限。
        - 首轮维护、全部 ``AsyncStartPort`` 与本次工具快照发布完成后才绑定请求代理并进入 ``ready``。
        - 任一步失败都会解除代理、逆序关闭已创建资源并保留失败状态，HTTP lifespan 不会开放。
        - 资源内部优雅等待不承担硬 deadline；容器按资源施加硬观察预算，越界任务由 supervisor 持有。
    """

    def __init__(
        self,
        *,
        plan: ApplicationRuntimePlan,
        material_registry: MaterialReadinessRegistry,
        artifact_purger_factory: ArtifactPurgerFactory | None = None,
        knowledge_authenticator: CurrentKnowledgeAccessReaderPort | None = None,
        knowledge_runtime_factory: KnowledgeRuntimeFactory | None = None,
        workbench_execution_identity: TaskWorkbenchIdentityPort | None = None,
        workbench_uploads: UploadQuestionReceiptPort | None = None,
        publication_committed: asyncio.Event | None = None,
        plugin_runtime: ApplicationPluginRuntime | None = None,
        startup_timeout_seconds: float,
        resource_close_timeout_seconds: float,
    ) -> None:
        """保存已校验快照并创建无 I/O 的延迟请求代理。

        参数:
            plan（ApplicationRuntimePlan）表示不含认证字段的唯一运行计划。
            material_registry（MaterialReadinessRegistry）表示本进程统一的材料准入快照。
            artifact_purger_factory（ArtifactPurgerFactory | None）表示可选的额外系统产物清理器工厂；
                只在 lifespan 的受限 I/O 工作单元内调用。
            knowledge_runtime_factory（KnowledgeRuntimeFactory | None）按安装绑定注入。未启用时不触碰知识资产。
            knowledge_authenticator（CurrentKnowledgeAccessReaderPort | None）表示当前身份状态读取端口；
                工作台按稳定账号和当前组织授权复核知识访问。
            workbench_execution_identity（TaskWorkbenchIdentityPort | None）表示工作台已受理任务的当前账户读取端口。
            workbench_uploads（UploadQuestionReceiptPort | None）读取上传提问的原文件回执和导入结果。
            publication_committed（asyncio.Event | None）在正式发布后提示任务恢复器重读权威状态。
            plugin_runtime（ApplicationPluginRuntime | None）表示外层提供的插件声明及资源管理器；
                缺省时由本容器创建并拥有。
            startup_timeout_seconds（float）表示本容器全部装配与资源启动共享的总预算秒数。
            resource_close_timeout_seconds（float）表示容器观察每个动态资源关闭的独立硬预算秒数；资源
                可在内部继续取消安全 drain，观察超时后由 supervisor 持有真实任务并继续关闭其余资源。

        异常:
            ValueError: 单资源关闭预算不是有限正秒数时抛出。
        """

        for field_name, value in (
            ("startup_timeout_seconds", startup_timeout_seconds),
            ("resource_close_timeout_seconds", resource_close_timeout_seconds),
        ):
            if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"正式运行时 {field_name} 必须是有限正秒数")
        if not isinstance(plan, ApplicationRuntimePlan):
            raise TypeError("运行时容器必须接收 ApplicationRuntimePlan")
        if not isinstance(material_registry, MaterialReadinessRegistry):
            raise TypeError("运行时容器必须接收材料准入快照")
        self._plan = plan
        self._material_registry = material_registry
        self._artifact_purger_factory = artifact_purger_factory
        if knowledge_runtime_factory is not None and knowledge_authenticator is None:
            raise ValueError("knowledge_access_reader_required")
        # 前台任务即使只使用文本，也要按当前账号复核。查询工厂只决定是否挂载知识服务。
        self._knowledge_authenticator = knowledge_authenticator
        self._knowledge_runtime_factory = knowledge_runtime_factory
        self._workbench_execution_identity = workbench_execution_identity
        self._workbench_uploads = workbench_uploads
        self._publication_committed = publication_committed
        self._plugin_runtime = plugin_runtime
        self.knowledge_available = False
        self._active_source_inspector: KnowledgeActiveSourcesPort | None = None
        self._conversation_service = LazyConversationService()
        self._request_governor = LazyRequestGovernor()
        self._readiness_service = LazyReadinessService()
        self._capability_service = LazyCapabilityCatalogService()
        self._resources: list[AsyncClosePort] = []
        self._shutdown_context: ContextVar[asyncio.Task[Any] | None] = ContextVar(
            "application-runtime-shutdown",
            default=None,
        )
        self._lifecycle_supervisor = LifecycleTaskSupervisor(close_scope_factory=self._shutdown_scope)
        self._startup_timeout_seconds = float(startup_timeout_seconds)
        self._resource_close_timeout_seconds = float(resource_close_timeout_seconds)
        self._state: RuntimeLifecycleState = "new"
        self._startup_task: asyncio.Task[Any] | None = None
        self._startup_settled = asyncio.Event()
        self._shutdown_task: asyncio.Task[list[BaseException]] | None = None
        self._shutdown_result_delivered = False
        self._deferred_cleanup_task: asyncio.Task[list[BaseException]] | None = None
        self._tool_snapshot: ToolSnapshotPublisher | None = None

    @property
    def has_deferred_cleanup(self) -> bool:
        """向 HTTP lifespan 转发未调度关闭、未交付失败结果及嵌套资源清理待办。"""
        observation = self._deferred_cleanup_task
        return (
            self._shutdown_task is None and self._state in {"failed", "closing"}
            or task_needs_observation(self._shutdown_task)
            or not self._shutdown_result_delivered and self._shutdown_task is not None
            and self._shutdown_task.done() and bool(self._shutdown_task.result())
            or task_needs_observation(observation)
            or observation is not None and observation.done() and bool(observation.result())
            or self._lifecycle_supervisor.has_deferred_cleanup
        )

    @property
    def conversation_service(self) -> LazyConversationService:
        """返回稳定会话代理；其委托只在 lifespan 成功后可用。

        返回:
            LazyConversationService: HTTP 路由持有的延迟会话服务代理。
        """

        return self._conversation_service

    async def inspect_active_sources(
        self,
        scope: KnowledgeScopeV1,
        selected_refs: tuple[str, ...] = (),
        *, snapshot: CurrentUserAccessSnapshotV1,
    ) -> ActiveSourceSnapshotV1:
        """向工作台提供活动版本收录资料的只读投影；关闭或未装配知识服务时失败关闭。"""
        if self._state != "ready" or self._active_source_inspector is None:
            raise RuntimeError("knowledge_environment_unavailable")
        return await self._active_source_inspector.inspect_active_sources(scope, selected_refs, snapshot=snapshot)

    @property
    def request_governor(self) -> LazyRequestGovernor:
        """返回稳定请求治理代理。

        返回:
            LazyRequestGovernor: HTTP 消息入口持有的延迟治理代理。
        """

        return self._request_governor

    @property
    def readiness_service(self) -> LazyReadinessService:
        """返回稳定 readiness 代理。

        返回:
            LazyReadinessService: 健康路由持有的延迟就绪检查代理。
        """

        return self._readiness_service

    @property
    def capability_service(self) -> LazyCapabilityCatalogService:
        """返回稳定能力目录代理。

        返回:
            LazyCapabilityCatalogService: 能力查询 API 与工作台装配共用的延迟目录端口。
        """

        return self._capability_service

    @property
    def lifecycle_state(self) -> RuntimeLifecycleState:
        """返回内部生命周期状态，供组合根测试验证启动失败与关闭状态转换。

        返回:
            RuntimeLifecycleState: ``new`` 到 ``closed`` 的当前容器状态。
        """

        return self._state

    @staticmethod
    async def _await_startup_operation(
        operation: Coroutine[Any, Any, _T],
        *,
        startup_deadline: float,
        isolated_task_callback: Callable[[asyncio.Task[Any]], None] | None = None,
    ) -> _T:
        """在容器启动总预算的剩余时间内执行一个装配或资源启动步骤。

        参数:
            operation（Coroutine[Any, Any, _T]）表示 runner 装配工作或资源 ``astart`` 协程。
            startup_deadline（float）表示事件循环单调时钟上的启动总截止时点，单位为秒。
            isolated_task_callback（Callable | None）接管未随取消退出的真实装配任务，补偿迟到资源。

        返回:
            _T: 当前步骤在总 deadline 内产出的原始结果。

        异常:
            HardLifecycleDeadlineExceeded: 总预算耗尽或当前步骤吞掉取消时抛出稳定超时原因。
        """

        remaining_seconds = startup_deadline - asyncio.get_running_loop().time()
        if remaining_seconds <= 0:
            operation.close()
            raise HardLifecycleDeadlineExceeded("RUNTIME_STARTUP_TIMEOUT")
        return await await_boundary_operation(
            operation,
            timeout_error=HardLifecycleDeadlineExceeded,
            timeout_seconds=remaining_seconds,
            timeout_reason="RUNTIME_STARTUP_TIMEOUT",
            isolated_task_callback=isolated_task_callback,
        )

    async def astart(self) -> None:
        """在 lifespan 内装配基础设施、执行首轮维护并原子开放请求委托。

        返回:
            None: 全部运行资源完成启动、首轮维护和本次工具快照发布后返回。

        异常:
            RuntimeError: 容器重复启动或状态不允许启动时抛出。
            Exception: PostgreSQL 结构/owner、治理 Schema、材料、上游配置或首轮维护失败时原样传播。
            BaseExceptionGroup: 启动与回滚关闭的调度或执行同时失败时，保留原启动错误和脱敏关闭失败。
        """

        if self._state != "new":
            raise RuntimeError("正式运行时容器只能启动一次")
        self._state = "starting"
        self._startup_task = asyncio.current_task()
        startup_deadline = asyncio.get_running_loop().time() + self._startup_timeout_seconds
        runner = BoundedBlockingIoRunner(
            max_workers=4,
            max_pending_operations=16,
            thread_name_prefix="lyraflock-storage-io",
        )
        io_resources = AsyncExitStack()
        self._resources = [io_resources]
        try:
            await io_resources.enter_async_context(runner)
            self._tool_snapshot = ToolSnapshotPublisher(
                self._plan.runtime_root, APPLICATION_RELEASE_IDENTITY_DIGEST + ":" + self._plan.build_commit,
                runner=runner,
            )
            io_resources.push_async_callback(self._tool_snapshot.aclose)
            catalog = supported_tool_catalog()
            self._tool_snapshot.publish(state="starting")
            await self._await_startup_operation(self._tool_snapshot.flush(), startup_deadline=startup_deadline)
            provider_profiles = await self._await_startup_operation(
                runner.run(partial(load_runtime_upstream_profiles, self._plan.upstreams)),
                startup_deadline=startup_deadline,
            )
            plugin_runtime = self._plugin_runtime or ApplicationPluginRuntime(
                self._plan.plugin_configuration_file, self._plan.runtime_root,
                self._plan.authorization_catalog, storage_generation=self._plan.storage.storage_generation,
                runtime_limits=self._plan.runtime_configuration.limits,
                model_provider_refs=self._plan.upstreams.provider_refs,
                model_resource_lock_directory=self._plan.upstreams.model_resource_lock_directory,
                model_max_concurrency=self._plan.upstreams.model_gateway_max_concurrency)
            await self._await_startup_operation(
                plugin_runtime.prepare_configuration(), startup_deadline=startup_deadline)
            capability_contribution_providers: tuple[CapabilityContributionProvider, ...] = (
                PluginCapabilityProvider(plugin_runtime.manager),)

            def build_runtime_task_tools(
                authorization: TaskKnowledgeAuthorization,
            ) -> TaskToolBundle:
                """复用同一插件管理器，任务只保存合同并在调用时申请短租约。"""
                return TaskToolBundle(plugin_runtime.manager, plugin_runtime.task_factory(authorization),
                                      partial(active_web_policy, plugin_runtime))

            injected_artifact_purgers = (
                await self._await_startup_operation(
                    runner.run(self._artifact_purger_factory),
                    startup_deadline=startup_deadline,
                )
                if self._artifact_purger_factory is not None
                else ()
            )
            storage_build = partial(
                build_application_storage_bundle,
                self._plan.storage,
                runner,
                artifact_purgers=injected_artifact_purgers,
                application_root=self._plan.runtime_root,
            )
            storage_bundle = await self._await_startup_operation(
                runner.run(storage_build),
                startup_deadline=startup_deadline,
            )
            self._resources.extend(storage_bundle.runtime_resources)
            plugin_runtime.bind_policy_store(PostgresPluginPolicyStore(storage_bundle.store.database))
            self._resources.append(plugin_runtime)
            optional_upstream_readiness = build_optional_upstream_readiness(
                self._material_registry,
                provider_profiles=provider_profiles,
            )
            if optional_upstream_readiness is not None:
                self._resources.append(optional_upstream_readiness)
            knowledge_runtime = None
            if self._knowledge_runtime_factory is not None and self._knowledge_authenticator is not None:
                knowledge_resources = AsyncExitStack()
                self._resources.append(knowledge_resources)
                dates = await self._await_startup_operation(
                    runner.run(load_production_knowledge_dates_v1),
                    startup_deadline=startup_deadline,
                )
                knowledge_runtime = await self._await_startup_operation(
                    knowledge_resources.enter_async_context(
                        self._knowledge_runtime_factory(
                            self._knowledge_authenticator,
                            dates,
                            startup_remaining_seconds=startup_deadline - asyncio.get_running_loop().time(),
                            blocking_io_runner=runner,
                        )
                    ),
                    startup_deadline=startup_deadline,
                    isolated_task_callback=lambda task: self._lifecycle_supervisor.track_late_start(
                        knowledge_resources, task,
                    ),
                )
                if knowledge_runtime is not None:
                    if knowledge_runtime.active_sources is None:
                        raise RuntimeError("knowledge_active_sources_unavailable")
                    self._active_source_inspector = knowledge_runtime.active_sources
                self.knowledge_available = knowledge_runtime is not None
            capability_service = CapabilityCatalogService(
                capability_contribution_providers=capability_contribution_providers,
                knowledge_available=self.knowledge_available,
            )
            request_governor = await self._await_startup_operation(
                runner.run(
                    partial(
                        build_application_request_governor,
                        self._plan,
                        database=storage_bundle.store.database,
                    )
                ),
                startup_deadline=startup_deadline,
            )
            services = build_conversation_services(
                request_governor=request_governor,
                plan=self._plan,
                task_tool_factory=build_runtime_task_tools,
                model_provider_plans=provider_profiles.models,
                plugin_configuration=plugin_runtime.configuration_service,
                knowledge_runtime=knowledge_runtime,
                task_identity_reader=self._knowledge_authenticator,
                workbench_execution_identity=self._workbench_execution_identity,
                workbench_uploads=self._workbench_uploads, publication_committed=self._publication_committed,
                store=storage_bundle.store,
                material_registry=self._material_registry,
                blocking_io_runner=runner,
                runtime_resources=self._resources,
            )
            readiness_service = build_application_readiness_service(
                self._plan,
                self._material_registry,
                required_material_domains=merge_material_domain_requirements(
                    (
                        MODEL_GATEWAY_REQUIRED_MATERIALS
                        if any(model.provider_enabled for model in provider_profiles.models)
                        else ()
                    ),
                ),
                components=(
                    *storage_bundle.readiness_components,
                    PluginReadiness(plugin_runtime.manager),
                    *((optional_upstream_readiness,) if optional_upstream_readiness is not None else ()),
                ),
            )
            for resource in self._resources:
                if isinstance(resource, AsyncLifecyclePort):
                    remaining_seconds = startup_deadline - asyncio.get_running_loop().time()
                    if remaining_seconds <= 0:
                        raise HardLifecycleDeadlineExceeded("RUNTIME_STARTUP_TIMEOUT")
                    await self._lifecycle_supervisor.start(
                        resource,
                        timeout_seconds=remaining_seconds,
                        timeout_reason="RUNTIME_STARTUP_TIMEOUT",
                    )
            task_service = services.tasks
            if task_service is not None:
                task_bindings = task_service.tool_bindings

                def publish_tool_state() -> None:
                    """资源启动完成后捕获装配投影并异步发布；关闭阶段不再登记 ready。"""
                    if self._state in {"starting", "ready"} and self._tool_snapshot is not None:
                        bindings = task_bindings.current_bindings()
                        self._tool_snapshot.publish(state="ready",
                            definition_hash=bindings.catalog.definition_hash,
                            software_definition_hash=catalog.definition_hash,
                            entries=instance_tool_entries(bindings))

                plugin_runtime.manager.set_state_observer(publish_tool_state)
                await self._await_startup_operation(self._tool_snapshot.flush(), startup_deadline=startup_deadline)
            if self._state != "starting":
                raise RuntimeError("runtime_startup_interrupted")
            self._conversation_service.bind(services)
            self._request_governor.bind(request_governor)
            self._readiness_service.bind(readiness_service)
            self._capability_service.bind(capability_service)
            self._state = "ready"
        except BaseException as start_error:
            if self._state == "starting":
                self._state = "failed"
            self._unbind_ports()
            # 主装配之后只等待统一回滚，关闭可以取得容器资源序列的完整快照。
            self._startup_settled.set()
            if self._tool_snapshot is not None:
                self._tool_snapshot.publish(state="stopped" if self._state in {"closing", "closed"} else "failed")
            try:
                close_failures = await asyncio.shield(self._ensure_shutdown_task())
            except BaseException as close_error:
                close_failures = [
                    preserve_lifecycle_control_flow(close_error)
                    or lifecycle_failure("RUNTIME_RESOURCE_CLOSE_FAILED", close_error),
                ]
            else:
                self._shutdown_result_delivered = True
            if close_failures:
                raise BaseExceptionGroup(
                    "正式运行时启动与资源关闭同时失败",
                    [start_error, *close_failures],
                ) from None
            raise
        finally:
            self._startup_settled.set()
            self._startup_task = None

    async def aclose(self) -> None:
        """先阻断新委托，再按所有权逆序关闭动态资源。

        返回:
            None: 尚未启动且没有关闭任务时直接返回；其他调用在关闭观察没有可报告失败时返回。
            越过预算的真实关闭由 supervisor 持有，观察超时通过异常报告。

        并发与重复调用:
            仍在启动时先取消主装配，等其停止向容器登记资源再取得关闭快照；启动回滚共用该关闭序列。
            未随取消结束的知识装配仍由 supervisor 持有，真实结束后沿同一资源锁补偿关闭。
            本容器关闭链内的资源重入直接返回，避免等待自身；外部观察者等待同一个关闭序列。
            序列结束后的调用共用延迟观察，重试未调度的关闭，并读取嵌套所有者的任务结果。
            观察者取消不取消共享任务，也不丢弃未交付结果。首次关闭序列的失败在后续调用中继续报告，
            不因迟到清理成功而改写；观察历史结果不会重复执行资源释放。

        异常:
            BaseExceptionGroup: 关闭序列或延迟观察存在失败时聚合抛出，保留控制流叶子；单个资源失败
                不阻止其他资源获得关闭机会。
            asyncio.CancelledError: 当前观察者被取消时传播，共享关闭或观察任务继续运行。
            BaseException: 关闭或观察任务创建失败时传播，未调度工作保留供后续调用重试。
        """

        close_owner = self._shutdown_context.get()
        if close_owner is not None and not close_owner.done():
            return
        if self._state == "closed" and (self._shutdown_task is None or self._shutdown_task.done()):
            if self._deferred_cleanup_task is None:
                self._deferred_cleanup_task = create_boundary_task(self._observe_deferred_cleanup())
            observation = self._deferred_cleanup_task
            late_close_failures = await asyncio.shield(observation)
            if self._deferred_cleanup_task is observation:
                self._deferred_cleanup_task = None
            initial_close_failures = self._shutdown_task.result() if self._shutdown_task is not None else []
            self._shutdown_result_delivered = True
            if initial_close_failures:
                raise BaseExceptionGroup("正式运行时资源关闭失败", [*initial_close_failures, *late_close_failures])
            if late_close_failures:
                raise BaseExceptionGroup("正式运行时延迟资源清理失败", late_close_failures)
            return
        if self._state == "new" and self._shutdown_task is None:
            self._state = "closed"
            return
        already_closing = self._state == "closing"
        self._state = "closing"
        self._unbind_ports()
        if not already_closing and self._startup_task is not None and not self._startup_settled.is_set():
            self._startup_task.cancel()
        if self._tool_snapshot is not None:
            self._tool_snapshot.publish(state="stopped")
        shutdown = self._ensure_shutdown_task()
        try:
            close_failures = await asyncio.shield(shutdown)
            self._shutdown_result_delivered = True
        finally:
            if shutdown.done():
                self._state = "closed"
        if close_failures:
            raise BaseExceptionGroup("正式运行时资源关闭失败", close_failures)

    def _ensure_shutdown_task(self) -> asyncio.Task[list[BaseException]]:
        """启动回滚和重复关闭共持一个序列，取消观察者不能开始第二次资源释放。"""
        if self._shutdown_task is None:
            self._shutdown_task = create_boundary_task(self._shutdown_resources())
            self._shutdown_task.set_name("application-runtime-close")
        return self._shutdown_task

    async def _shutdown_resources(self) -> list[BaseException]:
        """等待主装配停止向容器登记资源后统一关闭；迟到知识装配由原 supervisor 持有并补偿。"""
        try:
            if self._startup_task is not None:
                await self._startup_settled.wait()
            with self._shutdown_scope():
                return await self._close_resources()
        finally:
            if self._state == "closing":
                self._state = "closed"

    @contextmanager
    def _shutdown_scope(self) -> Iterator[None]:
        """绑定本容器真实关闭执行者；派生任务仅在原执行者未结束时拥有同链重入资格。

        产出:
            在实际关闭调用期间保持执行归属，退出时恢复原上下文。
        """
        shutdown_context = self._shutdown_context.set(asyncio.current_task())
        try:
            yield
        finally:
            self._shutdown_context.reset(shutdown_context)

    def _unbind_ports(self) -> None:
        """同步解除全部请求代理，确保关闭开始后不接受新工作。"""

        self._active_source_inspector = None
        self.knowledge_available = False
        self._capability_service.unbind()
        self._readiness_service.unbind()
        self._request_governor.unbind()
        self._conversation_service.unbind()

    async def _close_resources(self) -> list[BaseException]:
        """在逐资源硬观察预算内逆序关闭动态资源，最后排空工具快照并关闭 runner。

        返回:
            list[BaseException]: 本轮关闭与延迟观察中可报告的脱敏失败及原样保留的控制流；空列表表示本轮没有可报告失败。

        时间边界:
            每个资源独占 ``resource_close_timeout_seconds`` 秒硬观察预算；预算到达时 supervisor 请求取消
            并接管尚未结束的真实关闭任务，当前结果转为稳定原因码，后续资源仍获得完整关闭机会。资源
            内部的优雅等待阈值只决定何时开始取消与 drain，不扩大本层观察预算。
        """

        resources = tuple(self._resources)
        self._resources.clear()
        failures: list[BaseException] = []
        for resource in reversed(resources):
            try:
                await self._lifecycle_supervisor.close(
                    resource,
                    timeout_seconds=self._resource_close_timeout_seconds,
                    timeout_reason="RUNTIME_RESOURCE_CLOSE_TIMEOUT",
                )
            except HardLifecycleDeadlineExceeded as exc:
                failures.append(lifecycle_failure(str(exc), exc))
            except BaseException as exc:
                control_failure = preserve_lifecycle_control_flow(exc)
                failures.append(
                    control_failure
                    if control_failure is not None
                    else lifecycle_failure("RUNTIME_RESOURCE_CLOSE_FAILED", exc)
                )
        failures.extend(await self._observe_deferred_cleanup())
        return failures

    async def _observe_deferred_cleanup(self) -> list[BaseException]:
        """在单资源关闭预算内观察迟到启动与延迟关闭，超时仍保留 supervisor 所有权。

        返回:
            list[BaseException]: 本轮可报告的脱敏失败及原样保留的控制流；空列表表示本轮没有可报告失败。
        """

        return await self._lifecycle_supervisor.observe_deferred_cleanup(
            timeout_seconds=self._resource_close_timeout_seconds,
            timeout_reason="RUNTIME_DEFERRED_CLEANUP_TIMEOUT",
            failure_reason="RUNTIME_DEFERRED_CLEANUP_FAILED",
        )
