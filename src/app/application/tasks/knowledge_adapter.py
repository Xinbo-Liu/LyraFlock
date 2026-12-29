"""为知识工具提供任务的读取范围和实时授权入口，将知识服务错误转换为任务错误。"""

from pydantic import JsonValue

from agent_contracts.knowledge.analysis import KnowledgeAnalysisFailureCode
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.primitives import KnowledgeReadUnavailable
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.tooling import (
    KnowledgeAgentToolPort,
    KnowledgeToolAccessDenied,
    KnowledgeToolAccessUnavailable,
    KnowledgeToolContext,
)
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskObservation
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.authorization_diagnostics import _record_authorization_unavailable
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskDependencyUnavailable,
)
from app.application.tasks.knowledge_access import TaskKnowledgeSnapshotPort
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.recovery import knowledge_resource_failure, storage_authorization_failure
from app.observability.events import try_monotonic_start_ns

_KNOWLEDGE_FAILURES = {
    KnowledgeAnalysisFailureCode.UNAVAILABLE.value: ("knowledge_read_unavailable", True),
    KnowledgeResultReason.RETRIEVAL_UNAVAILABLE.value: ("knowledge_read_unavailable", True),
    KnowledgeResultReason.RESOURCE_SATURATED.value: ("knowledge_resource_saturated", True),
    KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED.value: ("knowledge_query_timeout", True),
    KnowledgeAnalysisFailureCode.INTEGRITY_FAILED.value: ("knowledge_integrity_failed", False),
    KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED.value: ("knowledge_integrity_failed", False),
}


class KnowledgeTaskAdapter:
    """按本轮执行身份获取授权快照，区分拒绝访问、授权暂不可用和知识服务故障。"""

    def __init__(
        self,
        tool: KnowledgeAgentToolPort,
        authorization: TaskKnowledgeSnapshotPort,
    ) -> None:
        """接入知识工具和授权服务，不在构造时缓存用户权限。"""
        self.authorization = authorization
        self.tool = tool

    @property
    def definition(self) -> ToolSpec:
        """沿用知识工具声明的参数和操作定义。"""
        return self.tool.definition

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """把模型参数和本次读取所需的上下文交给知识工具。

        任务所有者和执行凭证只用于读取访问快照。会话和消息标识按原值传递，
        由检索工具判断是否齐全。工具拒绝无效请求时，原样返回拒绝原因。
        只有明确归类的故障才转换为任务异常，由任务运行时决定是否重试。
        """

        async def current_access() -> CurrentUserAccessSnapshotV1:
            """用任务所属账号和本轮执行身份读取当前权限。授权服务不可用时记录诊断信息。"""
            started_at_ns = try_monotonic_start_ns()
            try:
                return await self.authorization.snapshot(
                    context.owner,
                    context.origin.authorization_input(),
                    execution_identity=context.execution_identity,
                    execution=True,
                )
            except (TaskAuthorizationUnavailable, StorageUnavailableError, StorageCommitOutcomeUnknown) as error:
                grant = context.execution_identity
                _record_authorization_unavailable(
                    error, metadata=context.origin.authorization_input(),
                    task_ref=None if grant is None else grant.task_ref,
                    round_number=None if grant is None else grant.round_number,
                    phase="execution_identity", started_at_ns=started_at_ns,
                )
                if isinstance(error, TaskAuthorizationUnavailable):
                    raise
                raise storage_authorization_failure(error) from error

        knowledge_context = KnowledgeToolContext(
            step_ref=context.step_ref,
            source_scope=context.source_scope,
            deadline_at=context.deadline_at,
            metadata={
                "knowledge_scope": context.knowledge_scope,
                "space_ref": context.space_ref,
                "conversation_id": context.conversation_id,
                "user_message_id": context.user_message_id,
            },
            current_access=current_access,
            observations=context.observations,
        )
        try:
            observation = await self.tool.execute(arguments, knowledge_context)
            reason = observation.data.get("reason")
            if observation.status == "unavailable" and isinstance(reason, str) and reason in _KNOWLEDGE_FAILURES:
                reason_code, retryable = _KNOWLEDGE_FAILURES[reason]
                raise TaskDependencyUnavailable(
                    "knowledge_read_unavailable", reason_code=reason_code, retryable=retryable,
                )
            if observation.status == "unavailable" and reason == KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE.value:
                raise TaskAuthorizationUnavailable("knowledge_access_state_unavailable", retryable=True)
            return observation
        except KnowledgeToolAccessDenied as error:
            raise TaskAuthorizationDenied(str(error)) from error
        except KnowledgeReadUnavailable as error:
            raise knowledge_resource_failure(error) from error
        except KnowledgeToolAccessUnavailable as error:
            raise TaskAuthorizationUnavailable(str(error)) from error
