"""受理评测作业的任务委托；只通过原控制通道重核身份，不生成登录凭据。"""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from pydantic import JsonValue

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.auth.task_identity_models import TaskExecutionIdentity, TaskOperationExecutionGrant
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime, require_knowledge_deadline_v1
from app.application.knowledge_access import EvaluationKnowledgeAccessReaderPort
from app.application.tasks.authorization import authorize_task_sources
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun, TaskState
from app.application.tasks.ports import TaskStorePort


class EvaluationTaskAuthority:
    """委托身份绑定原 run、候选、场景、任务轮、主体、资料选择和原截止。"""

    def __init__(
        self,
        *,
        reader: EvaluationKnowledgeAccessReaderPort,
        run_ref: str,
        target_digest: str,
        scenario_ref: str,
        owner: TaskOwner,
        original: CurrentUserAccessSnapshotV1,
        scope: KnowledgeScopeV1,
        source_refs: tuple[str, ...],
        deadline: KnowledgeCallerDeadlineV1,
        clock: Callable[[], tuple[datetime, int]],
        runtime: KnowledgeConversationRuntime,
        store: TaskStorePort,
    ) -> None:
        """构造参数只来自已受理评测及固定候选组合根，不接受模型传入身份。"""
        self.reader, self.run_ref, self.target_digest = reader, run_ref, target_digest
        self.scenario_ref, self.owner, self.original = scenario_ref, owner, original
        self.scope, self.source_refs, self.deadline = scope, source_refs, deadline
        self.clock, self.runtime, self.store = clock, runtime, store
        self._scope_ceiling = frozenset(original.effective_scope_refs)

    def restrict_scope(self, scope_refs: tuple[str, ...]) -> None:
        """会话/消息受理的上限只能继续收窄，后续权限恢复也不能扩大已受理委托。"""
        self._scope_ceiling = self._scope_ceiling.intersection(scope_refs)

    async def current(self) -> CurrentUserAccessSnapshotV1:
        """当前权限可缩窄；新增授权不扩大原作业范围，也不延长执行时间。"""
        require_knowledge_deadline_v1(self.deadline, self.clock)
        current = await self.reader.current_snapshot(self.scenario_ref, caller_deadline=self.deadline)
        current.verify_at(require_knowledge_deadline_v1(self.deadline, self.clock)[0])
        for name in ("identity_source", "user_account_ref", "organization_context_ref", "auth_session_ref"):
            if getattr(current, name) != getattr(self.original, name):
                raise TaskAuthorizationDenied("evaluation_subject_changed")
        return replace(
            current,
            department_refs=tuple(ref for ref in current.department_refs if ref in self.original.department_refs),
            position_refs=tuple(ref for ref in current.position_refs if ref in self.original.position_refs),
            effective_scope_refs=tuple(ref for ref in current.effective_scope_refs if ref in self._scope_ceiling),
        )

    async def prepare_round(self, run: TaskRun) -> ExecutionRound:
        """首次前台受理才签发同轮委托；请求重试由共用受理层先回放。"""
        current = await self.current()
        self._require_run(run)
        if run.round.deadline_at > self.deadline.expires_at:
            raise TaskAuthorizationDenied("evaluation_deadline_extended")
        grant = TaskOperationExecutionGrant(
            task_ref=run.task_ref,
            round_number=run.round.number,
            admitted_at=run.round.started_at,
            deadline_at=run.round.deadline_at,
            authorization_space_ref=self.owner.namespace,
            principal_id=self.owner.principal_id,
            identity_source=self.owner.source,
            run_ref=self.run_ref,
            target_digest=self.target_digest,
            scenario_ref=self.scenario_ref,
            auth_session_ref=current.auth_session_ref,
            organization_context_ref=current.organization_context_ref,
            scope_refs=current.effective_scope_refs,
            source_refs=self.source_refs,
            knowledge_scope_json=self.scope.canonical_bytes().decode("utf-8"),
        )
        return ExecutionRound.model_validate(
            {**run.round.model_dump(), "limits": run.round.limits, "execution_identity": grant}
        )

    def _require_run(self, run: TaskRun) -> None:
        """持久任务只能消费原固定候选及选件。"""
        if (
            run.owner != self.owner
            or run.source_scope != self.source_refs
            or run.metadata.get("knowledge_scope") != json.loads(self.scope.canonical_bytes())
            or run.metadata.get("evaluation_run_ref") != self.run_ref
            or run.metadata.get("evaluation_target_digest") != self.target_digest
            or run.metadata.get("evaluation_scenario_ref") != self.scenario_ref
        ):
            raise TaskAuthorizationDenied("evaluation_task_binding_changed")

    async def snapshot(
        self,
        owner: TaskOwner,
        metadata: dict[str, JsonValue],
        *,
        execution_identity: TaskExecutionIdentity | None = None,
        execution: bool = False,
    ) -> CurrentUserAccessSnapshotV1:
        """执行读取核对持久原轮委托；结果读取核当前原主体。"""
        if owner != self.owner:
            raise TaskAuthorizationDenied("evaluation_owner_changed")
        if not execution:
            return await self.current()
        if not isinstance(execution_identity, TaskOperationExecutionGrant):
            raise TaskAuthorizationUnavailable("evaluation_execution_identity_missing")
        grant = execution_identity
        if (
            grant.run_ref != self.run_ref
            or grant.target_digest != self.target_digest
            or grant.scenario_ref != self.scenario_ref
            or grant.source_refs != self.source_refs
            or grant.knowledge_scope_json != self.scope.canonical_bytes().decode("utf-8")
            or grant.deadline_at > self.deadline.expires_at
        ):
            raise TaskAuthorizationDenied("evaluation_execution_binding_changed")
        for after_source in (False, True):
            run = await self.store.inspect(owner, grant.task_ref)
            self._require_run(run)
            if run.round.execution_identity != grant:
                raise TaskAuthorizationUnavailable("evaluation_execution_identity_changed")
            if run.state not in {TaskState.QUEUED, TaskState.RUNNING}:
                raise TaskConflict("task_execution_no_longer_active")
            if not after_source:
                current = await self.current()
                if (
                    grant.auth_session_ref != current.auth_session_ref
                    or grant.organization_context_ref != current.organization_context_ref
                    or not grant.admitted_at <= current.created_at < grant.deadline_at
                ):
                    raise TaskAuthorizationDenied("evaluation_execution_identity_expired")
                current = replace(
                    current,
                    effective_scope_refs=tuple(ref for ref in current.effective_scope_refs if ref in grant.scope_refs),
                )
        return current

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """正文在每次采用或读取前，从固定候选重核真实来源。"""
        self._require_run(run)
        if run.state is TaskState.REVOKED:
            raise TaskAuthorizationDenied("evaluation_task_revoked")
        snapshot = await self.current()
        await authorize_task_sources(self.runtime, snapshot, source_bindings, self.deadline)

    async def authorize_execution(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """后台执行始终走原轮委托，不借前台查询替换身份。"""
        snapshot = await self.snapshot(
            run.owner, run.metadata, execution_identity=run.round.execution_identity, execution=True
        )
        await authorize_task_sources(self.runtime, snapshot, source_bindings, self.deadline)


class EvaluationTaskExecutionAuthorization:
    """将评测原轮委托与来源核验适配为任务执行授权端口。"""

    def __init__(self, authority: EvaluationTaskAuthority) -> None:
        """只绑定执行验证方法，不缓存允许结论。"""
        self.authority = authority

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """每个模型与工具步骤重新检查原轮委托。"""
        await self.authority.authorize_execution(run, source_bindings=source_bindings)
