"""固定候选评测复用统一任务执行器；检索诊断与完整用户任务分别保留真实观察。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256

from pydantic import JsonValue, ValidationError

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeMaterialAuthorizationV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1, KnowledgeSpaceResolutionV1
from agent_contracts.observability.diagnostics import DiagnosticEmitter
from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.ports import ModelPort
from app.application.conversation.contracts import ConversationOperationAdmission, StoredConversation
from app.application.conversation.finalization import snapshot_hash
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime, require_knowledge_deadline_v1
from app.application.conversation.message_actor import MessageActor
from app.application.conversation.message_execution import MessageExecutionConfig, MessageExecutionCoordinator
from app.application.knowledge_access import EvaluationKnowledgeAccessReaderPort
from app.application.model_configuration.service import FrozenTaskModelConfiguration
from app.application.tasks.errors import TaskAuthorizationDenied, TaskDependencyUnavailable
from app.application.tasks.knowledge_access import TaskKnowledgeSnapshotPort
from app.application.tasks.models import TaskOwner, TaskRun, TaskState, TaskStep
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.policy import DEFAULT_RUNTIME_CONFIGURATION, TASK_POLICY
from app.application.tasks.ports import TaskToolContext, TaskToolPort
from app.application.tasks.recovery import knowledge_reauthorization_failure
from app.application.tasks.runner import model_capacity
from app.application.tasks.runtime import build_application_task_runtime
from app.evaluation.conversation import (
    EvaluationConversationResources,
    EvaluationConversationService,
    EvaluationMessageContext,
    evaluation_message_actor,
)
from app.evaluation.identity import EvaluationTaskAuthority, EvaluationTaskExecutionAuthorization
from app.schemas.conversation import (
    AnswerTaskInteraction,
    ConversationMessageCreate,
    TaskQuestionAnswerInput,
)
from app.schemas.time_calibration import TimeCalibrationSnapshot
from knowledge_base.application.agent_tools.evidence import search_evidence_observation
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.application.query.gold import GoldGenerationPreparationV1, GoldPreparationRejectedV1
from knowledge_base.domain.query.observation import EvaluationQueryObservationV1, QueryCandidateBusinessIdentityV1
from knowledge_base.evaluation.axis_result import EvaluationStageMeasurementV1, TaskOutputValidationV1
from knowledge_base.evaluation.records import EvaluationTaskModelIdentityV1

type EvaluationConversationFactory = Callable[[], AbstractAsyncContextManager[EvaluationConversationResources]]


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationQueryExecutionObservationV1:
    """一次实际查询及其原阶段时间，不能代替任务输出。"""

    request: KnowledgeQueryRequest
    query: EvaluationQueryObservationV1
    measurement: EvaluationStageMeasurementV1


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationGoldRejectionObservationV1:
    """Gold 原文准备拒绝；未进行模型调用。"""

    rejection: GoldPreparationRejectedV1
    measurement: EvaluationStageMeasurementV1


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationEndToEndObservationV1:
    """统一任务的原状态、所有补查和步骤，仅在授权评阅生命周期内持有正文。"""

    request: KnowledgeQueryRequest
    queries: tuple[EvaluationQueryExecutionObservationV1, ...]
    run: TaskRun
    steps: tuple[TaskStep, ...]
    observations: tuple[TaskObservation, ...]
    source_bindings: tuple[TaskSourceBinding, ...]
    validation: TaskOutputValidationV1
    stages: tuple[EvaluationStageMeasurementV1, ...]
    model_identity: EvaluationTaskModelIdentityV1 | None = None


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationGoldGenerationObservationV1:
    """只从授权真实资料供应固定证据，任务自然回答不接收答案标签。"""

    preparation: GoldGenerationPreparationV1
    task: EvaluationEndToEndObservationV1
    stages: tuple[EvaluationStageMeasurementV1, ...]


class _ObservedQuery:
    """候选会话的私有应用适配，记录每次模型主动补查，不能注册生产路由。"""

    def __init__(self, flow: EvaluationApplicationFlowV1) -> None:
        """持有当前固定候选执行边界和原查询观察。"""
        self.flow = flow
        self.observations: list[EvaluationQueryExecutionObservationV1] = []

    async def resolve_default_scope(
        self,
        *,
        organization_context_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        preferred_scope: KnowledgeScopeV1 | None = None,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeSpaceResolutionV1:
        """评测始终解析原固定候选；不得访问生产默认空间或活动版本。"""
        result = await self.resolve_message_scope(
            space_ref=self.flow._space_ref, organization_context_ref=organization_context_ref, deadline=deadline,
            effective_scope_refs=effective_scope_refs,
        )
        if result.scope is None:
            return KnowledgeSpaceResolutionV1(None, None, result.reason)
        if preferred_scope is not None and result.scope != preferred_scope:
            return KnowledgeSpaceResolutionV1(None, None, KnowledgeResultReason.INTEGRITY_FAILED)
        return KnowledgeSpaceResolutionV1(result.scope, self.flow._space_ref)

    async def resolve_message_scope(
        self, *, space_ref: str, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        """评测范围来自冻结定义，不允许再解析成当前生产活动版本。"""
        return await self.flow._query.resolve_message_scope(
            space_ref=space_ref, organization_context_ref=organization_context_ref, deadline=deadline,
            effective_scope_refs=effective_scope_refs,
        )

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        """每一次工具调用都经过同一候选查询和验证器。"""
        observed = await self.flow._perform_query(request)
        self.observations.append(observed)
        return observed.query.envelope

    async def reauthorize(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """查询、历史与提交恢复均保留原用途，继续绑定固定候选。"""
        return await self.flow._query.reauthorize_candidate(request)


class _GoldTool:
    """固定资料轴的唯一资料供应者；不提供检索金标或预期答案。"""

    def __init__(
        self,
        preparation: GoldGenerationPreparationV1,
        flow: EvaluationApplicationFlowV1,
        access: EvaluationTaskAuthority,
    ) -> None:
        """固定本轴已授权定位的原资料，不接样本答案标签。"""
        self.preparation, self.flow, self.access = preparation, flow, access

    @property
    def definition(self) -> ToolSpec:
        """模型按原任务能力协议读取本轴已经授权定位的真实资料。"""
        return define_tool(
            tool_ref="knowledge.search",
            description="读取此任务已提供的原始参考资料及引用。",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
            owner=__name__,
            category="knowledge",
            operations=(
                ToolOperation(
                    "execute",
                    effect="external_read",
                    authorization="task",
                    recovery="block_unknown",
                    delegatable=True,
                ),
            ),
        )

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """正文采用前重授权；仅提供 preparation 的真实原文，不复制任何标准标签。"""
        preparation = self.preparation
        check = FinalizationReauthorizationRequestV1(
            preparation.request.knowledge_scope,
            await self.access.current(),
            self.access.deadline,
            preparation.finalization_basis,
        )
        allowed = await self.flow._query.reauthorize_candidate(check)
        allowed.verify_for(check)
        if allowed.status in {
            KnowledgeReauthorizationStatus.UNAVAILABLE,
            KnowledgeReauthorizationStatus.INTEGRITY_ERROR,
        }:
            raise knowledge_reauthorization_failure(
                "gold_authorization_unavailable", allowed.status, allowed.failure_reason,
            )
        if allowed.status is not KnowledgeReauthorizationStatus.ALLOWED:
            raise TaskAuthorizationDenied("gold_authorization_denied")
        generation = preparation.generation_input
        return search_evidence_observation(
            generation.evidence_bundle, generation, allowed, preparation.request.knowledge_scope, context.step_ref
        )


class EvaluationApplicationFlowV1:
    """前两轴诊断检索；后两轴使用同一持久任务循环，不把一次检索结果当成最终路由。"""

    def __init__(
        self,
        query: EvaluationQuerySessionV1,
        authority: EvaluationKnowledgeAccessReaderPort,
        gateway: ModelPort,
        *,
        space_ref: str,
        clock: Callable[[], tuple[datetime, int]],
        time_configuration: Callable[[], Awaitable[TimeCalibrationSnapshot]],
        new_uuidv7: Callable[[], str],
        new_ref: Callable[[str], str],
        as_of_label: Callable[[KnowledgeMaterialAuthorizationV1], str | None],
        open_conversations: EvaluationConversationFactory,
        run_ref: str,
        target_digest: str,
        knowledge_tool_factory: Callable[
            [KnowledgeConversationRuntime | None, TaskKnowledgeSnapshotPort], tuple[TaskToolPort, ...]
        ],
        display_timezone: str,
        model_identity: EvaluationTaskModelIdentityV1 | None = None,
        model_binding: TaskModelBinding | None = None,
        runtime_configuration: RuntimeConfiguration = DEFAULT_RUNTIME_CONFIGURATION,
        model_max_concurrency: int = 1,
        model_timeout_seconds: float = 30.0,
        diagnostic_emitter: DiagnosticEmitter | None = None,
    ) -> None:
        """组合根注入与安装及评测定义互核的空间和真实 PostgreSQL 生命周期，不能从模型或证据推断空间。"""
        self._space_ref = require_uuidv7_v1(space_ref, field_name="evaluation_space_ref")
        self._query, self._authority, self._gateway = query, authority, gateway
        self._clock, self._new_uuidv7, self._new_ref, self._as_of_label = clock, new_uuidv7, new_ref, as_of_label
        self._time_configuration = time_configuration
        self._open_conversations = open_conversations
        self._run_ref = require_uuidv7_v1(run_ref, field_name="evaluation_run_ref")
        self._target_digest = target_digest
        self._display_timezone = display_timezone
        self._model_identity = model_identity
        self._model_binding = model_binding
        self._runtime_configuration = runtime_configuration
        self._model_max_concurrency, self._model_timeout_seconds = model_max_concurrency, model_timeout_seconds
        self._diagnostic_emitter = diagnostic_emitter
        self._knowledge_tool_factory = knowledge_tool_factory

    def _require_deadline(self, deadline: KnowledgeCallerDeadlineV1) -> tuple[datetime, int]:
        """执行和测量复用原双时钟预算。"""
        return require_knowledge_deadline_v1(deadline, self._clock)

    async def _request(
        self,
        query_text: str,
        scope: KnowledgeScopeV1,
        scenario_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        *,
        source_refs: tuple[str, ...] = (),
    ) -> KnowledgeQueryRequest:
        """空间固定为已核候选，选材来自调用选择；均不从标准证据猜测或扩大。"""
        self._require_deadline(deadline)
        snapshot = await self._authority.current_snapshot(scenario_ref, caller_deadline=deadline)
        return KnowledgeQueryRequest(
            self._new_uuidv7(),
            self._new_ref("conv"),
            self._new_ref("msg"),
            query_text,
            scope,
            snapshot,
            deadline,
            source_refs=source_refs,
            expected_space_ref=self._space_ref,
        )

    async def _perform_query(self, request: KnowledgeQueryRequest) -> EvaluationQueryExecutionObservationV1:
        """保留每次真实检索的授权事件和实际时间，不共用另一轴观察。"""
        _, started = self._require_deadline(request.caller_deadline)
        observed = await self._query.evaluate_query(request)
        observed.envelope.verify_request(request)
        return EvaluationQueryExecutionObservationV1(
            request, observed, EvaluationStageMeasurementV1("query", started, self._clock()[1])
        )

    async def execute_query(
        self,
        query_text: str,
        scope: KnowledgeScopeV1,
        scenario_ref: str,
        caller_deadline: KnowledgeCallerDeadlineV1,
        *,
        source_refs: tuple[str, ...] = (),
    ) -> EvaluationQueryExecutionObservationV1:
        """独立执行检索轴；稠密检索调用嵌入模型，不调用生成模型。"""
        request = await self._request(query_text, scope, scenario_ref, caller_deadline, source_refs=source_refs)
        return await self._perform_query(request)

    async def execute_end_to_end(
        self,
        query_text: str,
        scope: KnowledgeScopeV1,
        scenario_ref: str,
        caller_deadline: KnowledgeCallerDeadlineV1,
        *,
        source_refs: tuple[str, ...] = (),
        user_replies: tuple[str, ...] = (),
    ) -> EvaluationEndToEndObservationV1:
        """从原问题执行真实任务，模型可继续补查、委派 reader、计算、澄清或自由综合。"""
        if type(user_replies) is not tuple or len(user_replies) > 16:
            raise KnowledgeContractError("evaluation_user_replies_invalid")
        for reply in user_replies:
            if not isinstance(reply, str) or not reply.strip():
                raise KnowledgeContractError("evaluation_user_replies_invalid")
            try:
                ConversationMessageCreate(message_text=reply)
                require_scalar_unicode_v1(reply, field_name="evaluation user reply")
            except (KnowledgeContractError, ValidationError):
                raise KnowledgeContractError("evaluation_user_replies_invalid") from None
        request = await self._request(query_text, scope, scenario_ref, caller_deadline, source_refs=source_refs)
        return await self._execute_task(request, scenario_ref, user_replies=user_replies)

    async def _execute_task(
        self,
        request: KnowledgeQueryRequest,
        scenario: str,
        gold: GoldGenerationPreparationV1 | None = None,
        *,
        user_replies: tuple[str, ...] = (),
    ) -> EvaluationEndToEndObservationV1:
        """完整消息受理、任务执行、轮次提交与授权读取均走正式用例。"""
        if (
            type(user_replies) is not tuple
            or len(user_replies) > 16
            or any(not isinstance(reply, str) or not reply.strip() for reply in user_replies)
        ):
            raise KnowledgeContractError("evaluation_user_replies_invalid")
        now, started = self._require_deadline(request.caller_deadline)
        original = request.current_user_access_snapshot
        namespace = "eval_" + sha256(f"{self._run_ref}:{scenario}:{request.conversation_id}".encode()).hexdigest()[:32]
        owner = TaskOwner(source=original.identity_source, namespace=namespace, principal_id=original.user_account_ref)
        query = _ObservedQuery(self)
        runtime = KnowledgeConversationRuntime(
            query, None, self._clock, self._new_uuidv7, self._as_of_label, analysis=self._query.analysis,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        async with self._open_conversations() as resources:
            authority = EvaluationTaskAuthority(
                reader=self._authority,
                run_ref=self._run_ref,
                target_digest=self._target_digest,
                scenario_ref=scenario,
                owner=owner,
                original=original,
                scope=request.knowledge_scope,
                source_refs=request.source_refs,
                deadline=request.caller_deadline,
                clock=self._clock,
                runtime=runtime,
                store=resources.tasks,
            )
            current = await authority.current()
            authority.restrict_scope(current.effective_scope_refs)
            conversation = StoredConversation(
                conversation_id=request.conversation_id,
                authorization_space_ref=namespace,
                context_snapshot_ref=self._new_ref("ctxs"),
                audit_ref=self._new_ref("aud"),
                context_snapshot_hash=snapshot_hash(
                    {
                        "run_ref": self._run_ref,
                        "target_digest": self._target_digest,
                        "scenario_ref": scenario,
                        "owner": owner.model_dump(),
                        "knowledge_scope": json.loads(request.knowledge_scope.canonical_bytes()),
                        "source_refs": request.source_refs,
                    }
                ),
                scope_ceiling_refs=tuple(sorted(current.effective_scope_refs)),
                knowledge_scope=request.knowledge_scope,
                created_at=now,
                updated_at=now,
            )
            await resources.conversations.add_operation_conversation(
                conversation,
                ConversationOperationAdmission(
                    audit_ref=conversation.audit_ref,
                    run_ref=self._run_ref,
                    target_digest=self._target_digest,
                    scenario_ref=scenario,
                    identity_source=owner.source,
                    principal_id=owner.principal_id,
                    auth_session_ref=current.auth_session_ref,
                    organization_context_ref=current.organization_context_ref,
                    original_deadline=request.caller_deadline.expires_at,
                ),
            )
            tasks = build_application_task_runtime(
                store=resources.tasks,
                model=self._gateway,
                authorization=authority,
                runtime_configuration=self._runtime_configuration,
                model_semaphore=model_capacity(self._model_max_concurrency),
                model_timeout_seconds=self._model_timeout_seconds,
                model_configuration=(None if self._model_binding is None else
                                     FrozenTaskModelConfiguration(self._model_binding, self._gateway)),
                time_configuration=self._time_configuration,
                diagnostic_emitter=self._diagnostic_emitter,
                execution_authorization=EvaluationTaskExecutionAuthorization(authority),
                round_admission=authority,
                display_timezone=self._display_timezone,
                contributed_tools=(
                    self._knowledge_tool_factory(runtime, authority)
                    if gold is None
                    else (_GoldTool(gold, self, authority),)
                ),
                clock=lambda: self._clock()[0],
                maximum_deadline=request.caller_deadline.expires_at,
            )
            first_message = True

            def message_ref(prefix: str) -> str:
                """原请求用户消息引用在首次实际预占采用，后续引用由同一工厂产生。"""
                nonlocal first_message
                if prefix == "msg" and first_message:
                    first_message = False
                    return request.user_message_id
                return self._new_ref(prefix)

            service = EvaluationConversationService(
                resources=resources, tasks=tasks, authority=authority, space_ref=self._space_ref, new_ref=message_ref
            )
            coordinator = MessageExecutionCoordinator(
                service,
                resources.governor,
                MessageExecutionConfig(
                    deadline_seconds=self._runtime_configuration.timeout_seconds,
                    clock=self._clock,
                    maximum_deadline=request.caller_deadline.expires_at,
                ),
                actor_for=evaluation_message_actor,
            )
            scenario_ref = "evaluation_" + sha256(f"{self._run_ref}:{scenario}".encode()).hexdigest()[:32]
            context = EvaluationMessageContext(
                MessageActor(namespace, scenario_ref, tuple(sorted(current.effective_scope_refs)), scenario_ref)
            )
            message = ConversationMessageCreate(
                message_text=request.query_text, idempotency_key_ref=self._new_ref("idem")
            )
            steps: tuple[TaskStep, ...] = ()
            bindings: tuple[TaskSourceBinding, ...] = ()
            authorized = False
            try:
                for turn in range(len(user_replies) + 1):
                    response = await coordinator.execute(
                        conversation_id=request.conversation_id,
                        request=message,
                        trace_id=self._new_ref("trc"),
                        trusted_context=context,
                        caller_deadline=request.caller_deadline,
                    )
                    run = await service.committed_round(response)
                    while run.state in {TaskState.QUEUED, TaskState.RUNNING}:
                        observed_at, _ = self._require_deadline(request.caller_deadline)
                        remaining = (request.caller_deadline.expires_at - observed_at).total_seconds()
                        await tasks.wait(
                            owner, run.task_ref, timeout_seconds=min(remaining, TASK_POLICY.foreground_limit_seconds)
                        )
                        run = await service.committed_round(response)
                    if (
                        run.state is not TaskState.WAITING_INPUT
                        or run.reason != "user_input"
                        or turn == len(user_replies)
                    ):
                        break
                    if run.question_step_ref is None:
                        raise KnowledgeContractError("evaluation_question_identity_missing")
                    message = ConversationMessageCreate(
                        idempotency_key_ref=self._new_ref("idem"),
                        interaction=AnswerTaskInteraction(
                            task_ref=run.task_ref,
                            round_number=run.round.number,
                            question_step_ref=run.question_step_ref,
                            expected_revision=run.revision,
                            answer=TaskQuestionAnswerInput(text=user_replies[turn]),
                        ),
                    )
                bindings = await resources.tasks.bindings(owner, run.task_ref)
                await authority.authorize(run, source_bindings=bindings)
                steps = await tasks.events(owner, run.task_ref)
                authorized = True
            except (TaskAuthorizationDenied, TaskDependencyUnavailable, KnowledgeContractError):
                admitted = await resources.tasks.find_request(
                    owner, f"{request.conversation_id}:{request.user_message_id}"
                )
                if admitted is None:
                    raise
                run = await resources.tasks.inspect(owner, admitted.task_ref)
                bindings, steps = (), ()
            finally:
                await tasks.aclose()
            finished = self._clock()[1]
            observations = tuple(
                read_task_observation(item.result_json)
                for item in steps
                if item.kind in {"tool", "delegation"} and item.state == "completed" and item.result_json is not None
            )
            available = {item.citation_id: item for observation in observations for item in observation.citations}
            citation_check = run.result is not None and all(
                available.get(item.citation_id) == item for item in run.result.citations
            )
            budget = run.round
            budget_check = (
                budget.model_calls <= budget.limits.model_calls
                and budget.tool_calls <= budget.limits.tool_calls
                and budget.delegation_tasks <= budget.limits.delegations
                and run.updated_at <= budget.deadline_at <= request.caller_deadline.expires_at
            )
            valid = run.state is TaskState.COMPLETED and citation_check and budget_check and authorized
            validation = TaskOutputValidationV1(
                "validated" if valid else "rejected",
                run.state.value,
                citation_check,
                budget_check,
                authorized,
                run.reason,
            )
            return EvaluationEndToEndObservationV1(
                request,
                tuple(query.observations) if authorized else (),
                run,
                steps,
                observations,
                bindings,
                validation,
                (
                    EvaluationStageMeasurementV1("generation", started, finished),
                    EvaluationStageMeasurementV1("precommit", finished, self._clock()[1]),
                ),
                self._model_identity,
            )

    async def execute_gold(
        self,
        query_text: str,
        scope: KnowledgeScopeV1,
        scenario_ref: str,
        caller_deadline: KnowledgeCallerDeadlineV1,
        targets: tuple[QueryCandidateBusinessIdentityV1, ...],
        *,
        source_refs: tuple[str, ...] = (),
    ) -> EvaluationGoldGenerationObservationV1 | EvaluationGoldRejectionObservationV1:
        """Gold 只装配真实授权原文；原答案标签和规范声明从不进入任务目标。"""
        request = await self._request(query_text, scope, scenario_ref, caller_deadline, source_refs=source_refs)
        _, started = self._require_deadline(caller_deadline)
        preparation = await self._query.prepare_gold_generation(request, targets)
        if preparation.request != request:
            raise KnowledgeContractError("knowledge_evaluation_gold_request_mismatch")
        measurement = EvaluationStageMeasurementV1("query", started, self._clock()[1])
        if isinstance(preparation, GoldPreparationRejectedV1):
            return EvaluationGoldRejectionObservationV1(preparation, measurement)
        task = await self._execute_task(request, scenario_ref, preparation)
        return EvaluationGoldGenerationObservationV1(preparation, task, (measurement, *task.stages))
