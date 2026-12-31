"""工作台依赖的明确应用端口；不传递运行容器或生命周期控制权。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1
from agent_contracts.observability.runtime_logs import RuntimeLogQueryV1
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.agents.directory import AgentDirectoryPort
from app.application.capabilities import CapabilityCatalogPort
from app.application.collaboration.service import CollaborationService
from app.application.conversation.idempotency import MessageSubmission
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.application.conversation.recycle import ConversationRecycleService
from app.application.conversation.use_case_ports import ConversationUseCasePort
from app.application.readiness import ReadinessServicePort
from app.schemas.context import TrustedContext
from app.schemas.conversation import ConversationCitationsData, ConversationDetailData
from app.schemas.feedback import FeedbackReference
from app.schemas.web import WebCapabilities
from business_workbench.control.evaluation import EvaluationManagement
from business_workbench.control.evaluation_definitions import EvaluationDefinitionManagement
from business_workbench.control.evaluation_preparation import EvaluationPreparationUseCases
from business_workbench.management_contracts import KnowledgeManagementPort
from business_workbench.preview_io import MaterialContentReader
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.ports.preview import SourcePreviewCatalogPortV1
from knowledge_base.ports.processing import ProcessingReaderPortV1
from knowledge_base.ports.publication import PublicationRepositoryPortV1


class ActiveSourceInspector(Protocol):
    """同一只读快照中的活动版本资料及批量所选目录摘要。"""

    async def __call__(
        self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (),
        *, snapshot: CurrentUserAccessSnapshotV1,
    ) -> ActiveSourceSnapshotV1:
        """在指定空间快照中批量读取活动版本收录的资料及所选来源摘要。"""


type PreviewReceiptReader = Callable[[str, str, ManagementAccessContextV1], Awaitable[str | None]]


class DiagnosticQueryInvalid(ValueError):
    """宿主拒绝诊断查询，HTTP 可映射为公开参数错误。"""


class DiagnosticReader(Protocol):
    """只读诊断的有界读取端口，不允许 HTTP 持有宿主进程执行能力。"""

    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1
    ) -> T:
        """取得指定诊断视图，不修改宿主状态。"""


class WorkbenchConversationPort(ConversationUseCasePort, Protocol):
    """工作台会话端口，提供原提交核对与原消息投影恢复。"""

    @property
    def collaboration(self) -> CollaborationService | None:
        """由应用运行时显式装配的协作用例。"""

    async def web_capabilities(self, context: TrustedContext) -> WebCapabilities | None:
        """当前实例和请求主体可选的检索方式。"""
        ...

    def parallel_limits(self) -> tuple[int, int]:
        """单会话与单账号活动任务上限。"""
        ...

    def agent_tool_refs(self) -> set[str]:
        """当前可供配置的内部操作，运行时再复核授权。"""
        ...

    @property
    def agent_directory(self) -> AgentDirectoryPort | None:
        """工作台专属智能体目录，不影响已有公开客户端接口。"""

    async def message_feedback(self, conversation_id: str, message_id: str, *,
                                trusted_context: TrustedContext) -> FeedbackReference:
        """所有角色均可读取本人消息安全引用，不读取正文或完整日志。"""

    @property
    def recycle(self) -> ConversationRecycleService:
        """当前账户的聊天回收用例，恢复不重启任务。"""

    async def get_conversation(
        self, conversation_id: str, message_limit: int, before_message_id: str | None,
        *, trusted_context: TrustedContext, unavailable_placeholders: bool = False,
    ) -> ConversationDetailData:
        """标明历史结果的当前可用性，供工作台给出明确的读取提示。"""

    async def get_conversation_citation_sources(
        self, conversation_id: str, message_id: str, *, trusted_context: TrustedContext,
    ) -> tuple[ConversationCitationsData, dict[str, tuple[TaskSourceBinding, ...]]]:
        """原引用及步骤来源身份共用当前权限读取，展示投影由工作台负责。"""

    async def read_message_submission(
        self, conversation_id: str, idempotency_key_ref: str, *, trusted_context: TrustedContext
    ) -> MessageSubmission | None:
        """恢复同一账户和组织内可提交的原消息投影并读取状态，不创建新任务。"""


@dataclass(frozen=True, slots=True)
class WorkbenchApplicationServices:
    """会话与公开运行视图的用例依赖；每项只交付所需能力。"""

    conversation: WorkbenchConversationPort
    execution: MessageExecutionCoordinator[TrustedContext]
    readiness: ReadinessServicePort
    capabilities: CapabilityCatalogPort
    inspect_active_sources: ActiveSourceInspector
    knowledge_ready: Callable[[], bool]
    diagnostics: DiagnosticReader


@dataclass(frozen=True, slots=True)
class WorkbenchControlServices:
    """管理员应用用例；知识空间仍由知识领域拥有，不由 HTTP 保存副本。"""

    knowledge: KnowledgeManagementPort
    preview: SourcePreviewCatalogPortV1
    evaluation: EvaluationManagement
    definitions: EvaluationDefinitionManagement
    preparation: EvaluationPreparationUseCases
    material_content: MaterialContentReader
    caller_uid: int | None
    processing: ProcessingReaderPortV1 | None = None
    publications: PublicationRepositoryPortV1 | None = None
    read_preview_time: PreviewReceiptReader | None = None
