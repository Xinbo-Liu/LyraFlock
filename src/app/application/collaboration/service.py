"""工作台协作用例。受理时检查用户目标、图、可选模型和可用身份，执行时再做实时授权。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from app.application.agents.directory import AgentError
from app.application.collaboration.access import CollaborationAccess
from app.application.collaboration.identity import issue_grant
from app.application.collaboration.models import GroupRecord, GroupRepository
from app.application.collaboration.planner import AutomaticPlanner
from app.application.collaboration.scheduler import CollaborationScheduler
from app.application.collaboration.state import affected_keys, control, evaluate, next_delay
from app.application.conversation.contracts import AsyncConversationQueryPort
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskDependencyUnavailable
from app.schemas import collaboration
from app.schemas.agents import CollaborationMode
from app.schemas.collaboration import (
    CollaborationControl,
    CollaborationCreate,
    CollaborationNode,
    CollaborationPage,
    CollaborationPlan,
    CollaborationView,
)
from app.schemas.context import TrustedContext
from app.schemas.planning import PlanningRequest, PlanningResult


class CollaborationService:
    """所有入口首先核会话所有权，随后比较组版本；后台不得改变用户已选择的智能体。"""

    def __init__(self, scheduler: CollaborationScheduler, repository: GroupRepository,
                 access: CollaborationAccess, planner: AutomaticPlanner, *,
                 queries: AsyncConversationQueryPort, mode: CollaborationMode) -> None:
        """通过查询端口读取草稿的会话范围，受理和重算由独立的授权与调度入口处理。"""
        self.mode = mode
        self._scheduler = scheduler
        self._planner = planner
        self._store = repository
        self._queries = queries
        self._access = access

    def require_submission(self, mode: str) -> None:
        """关闭新建入口仍可读取和处理已经受理的组，不给历史操作派发新的规划调用。"""
        if self.mode == "paused" or mode == "auto" and self.mode != "auto":
            raise AgentError("collaboration_paused", 409)

    async def plan(self, trusted: TrustedContext, conversation: str, command: PlanningRequest) -> PlanningResult:
        """已验证的同一规划请求重传返回原结果，选择直接执行时复用协作组幂等受理。"""
        context = await self._access.context(trusted, conversation)
        self.require_submission("auto")
        result = await self._planner.propose(context, conversation, command)
        if result.plan is not None:
            if command.execute:
                create = CollaborationCreate(**result.plan.model_dump(), operation_id=command.operation_id)
                result.group = await self.create(context, conversation, create)
            else:
                for step in result.plan.steps:
                    await self._access.validate_step(context, conversation, "auto", step)
        return result

    async def create(
        self, trusted: TrustedContext, conversation: str, request: CollaborationCreate,
    ) -> CollaborationView:
        """完整验图后才持久受理，竞态重传由存储唯一约束决定。"""
        current = await self._access.context(trusted, conversation)
        plan = CollaborationPlan(goal=request.goal, mode=request.mode, steps=request.steps)
        digest = sha256(json.dumps(plan.model_dump(mode="json"), sort_keys=True,
                                   separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        existing = await self._store.find(task_owner(current), conversation, request.operation_id, digest)
        if existing is not None:
            return existing.view
        self.require_submission(plan.mode)
        nodes = [
            CollaborationNode(
                key=step.key, agent=await self._access.validate_step(current, conversation, plan.mode, step),
            )
            for step in plan.steps
        ]
        group = "group_" + uuid4().hex
        now = datetime.now(UTC)
        view = CollaborationView(
            group_ref=group, conversation_id=conversation, plan=plan, revision=1,
            state="running", created_at=now, updated_at=now, nodes=nodes,
        )
        record = GroupRecord(view=view, grant=issue_grant(current, group))
        evaluate(record)
        saved = await self._store.create(record, request.operation_id, digest)
        self._scheduler.wake()
        return saved.view

    async def _drafts(self, context: TrustedContext, record: GroupRecord) -> list[collaboration.CollaborationDraft]:
        """受阻或已确认缩小范围的末步共享同一会话范围，各自按接收角色核权。"""
        view = record.view
        if view.state not in {"waiting", "partial"} or view.interruption or record.stopping:
            return []
        targets = [node for node in view.nodes if record.is_delivery(node.key)
                   and (node.state == "blocked" or record.limited_delivery(node))]
        if not targets:
            return []
        stored = await self._queries.get_conversation_context(
            authorization_space_ref=context.authorization_space_ref,
            conversation_id=view.conversation_id, history_limit=0,
        )
        if stored is None:
            return []
        drafts = []
        for target in targets:
            missing = record.missing_inputs(target.key)
            if not record.requires_missing(missing):
                continue
            step = record.step(target.key)
            try:
                sources = await self._access.draft_sources(
                    context, record, step, preferred_scope=stored.conversation.knowledge_scope,
                )
            except (AgentError, TaskDependencyUnavailable):
                continue
            if sources:
                missing.update(key for key in step.needs if key not in sources)
                drafts.append(collaboration.CollaborationDraft(
                    key=target.key, sources=sources, missing=sorted(missing),
                ))
        return drafts

    async def get(self, trusted: TrustedContext, conversation: str, group: str) -> collaboration.CollaborationDetail:
        """重查已授权的只读草稿。核权期间组修订变动时，仅返回新状态。"""
        context = await self._access.context(trusted, conversation)
        owner = task_owner(context)
        record = await self._store.get(owner, conversation, group)
        drafts = await self._drafts(context, record)
        if drafts:
            current = await self._store.get(owner, conversation, group)
            if current.view.revision != record.view.revision:
                record, drafts = current, []
        return collaboration.CollaborationDetail(**record.view.model_dump(), drafts=drafts)

    async def page(self, trusted: TrustedContext, conversation: str, before: str | None = None) -> CollaborationPage:
        """只返回本人会话中的图和计划，上游正文不进入目录。"""
        context = await self._access.context(trusted, conversation)
        return await self._store.page(task_owner(context), conversation, before)

    async def decide(self, trusted: TrustedContext, conversation: str, group: str,
                     decision: CollaborationControl) -> CollaborationView:
        """修订冲突时拒绝覆盖其他窗口的选择；重新执行只改动指定分支及后继。"""
        context = await self._access.context(trusted, conversation)
        record = await self._store.get(task_owner(context), conversation, group)
        interrupted = record.view.interruption
        control(record, decision)
        if interrupted and decision.action in {"stop", "recheck"}:
            # 用户重新登录后以本人的原分区授权核对旧操作。受理标识及尝试编号均不变化。
            record.grant = issue_grant(context, group)
            record.failures = 0
        if decision.action in {"retry", "revise"} and decision.step_key:
            for key in sorted(affected_keys(record.view, decision.step_key)):
                record.node(key).agent = await self._access.validate_step(context, conversation, record.view.plan.mode,
                                                                  record.step(key))
            # 用户明确重新发起才允许使用当前会话确认的有限委托。
            if record.grant.deadline_at <= datetime.now(UTC):
                record.grant = issue_grant(context, group)
            record.failures = 0
        if not await self._store.save(record, delay=next_delay(record)):
            raise AgentError("collaboration_version_changed")
        self._scheduler.wake()
        return record.view
