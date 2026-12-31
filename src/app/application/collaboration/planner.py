"""基于模型能力的有限任务规划。模型只提出分工建议，受理、授权、工具选件及图校验由宿主持有。"""

import json
from functools import partial
from hashlib import sha256

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from agent_runtime.errors import ModelInputTooLarge, ModelNotDispatched, ModelResponseInvalid, ModelUnavailable
from app.application.agents.directory import AgentActor, AgentError
from app.application.collaboration.access import CollaborationAccess, CollaborationStepError
from app.application.collaboration.inputs import check_source
from app.application.collaboration.planning_model import PlanningJournal, PlanningKey, PlanningModel
from app.application.collaboration.proposal import Candidate, build_request, to_plan
from app.application.conversation.errors import ConversationServiceError
from app.application.model_configuration.service import (
    ModelConfigurationConflict,
    ModelConfigurationInvalid,
    ModelConfigurationUnavailable,
)
from app.application.tasks.authorization import task_identity_reference, task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskDependencyUnavailable
from app.schemas.agents import AgentChoice
from app.schemas.context import TrustedContext
from app.schemas.planning import PLANNING_CANDIDATE_LIMIT, PlanningRequest, PlanningResult


class AutomaticPlanner:
    """每次发起至多一次无工具调用，已确认的历史计划按原操作读取，模型不可递归创建任务。"""

    def __init__(self, journal: PlanningJournal, access: CollaborationAccess, model: PlanningModel) -> None:
        """台账记录每次规划，派发前后共用同一套访问校验。"""
        self._journal = journal
        self._access = access
        self._model = model

    async def propose(self, context: TrustedContext, conversation: str, command: PlanningRequest) -> PlanningResult:
        """会话已裁剪。按操作键读取原提案，仅新请求允许派发。"""
        digest = sha256(json.dumps(command.model_dump(mode="json"), sort_keys=True,
                                   separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        key = PlanningKey(task_owner(context), conversation, command.operation_id, digest)
        # 先按步骤核对保留分工，避免目录筛选掩盖具体的版本或选材冲突。
        files = await self._inputs(context, conversation, command)
        candidates = await self._candidates(context, command)
        result = await self._journal.begin(key)
        if result is None:
            result = await self._generate(key, context, command, candidates, files)
            await self._journal.finish(key, result)
        return result

    async def _candidates(self, context: TrustedContext, command: PlanningRequest) -> list[Candidate]:
        """只使用当前可用的发布配置。指定身份、版本、手工固化的分工优先，不替换过期版本。"""
        directory = self._access.conversations.agent_directory
        if directory is None:
            raise AgentError("collaboration_unavailable", 503)
        explicit = command.participants
        required = explicit or [step.agent for step in command.fixed]
        candidates: list[Candidate] = []
        for card in await directory.catalog(AgentActor.from_context(context)):
            profile = card.published_profile
            if not card.can_use or profile is None or profile.collaboration != "auto" or not card.published_version:
                continue
            if "knowledge" in profile.capabilities and self._access.authorization.runtime is None:
                continue
            choice = AgentChoice(agent_id=card.agent_id, version=card.published_version)
            if explicit and choice not in explicit:
                continue
            attachments = bool(card.published_usage and card.published_usage.allow_attachments)
            candidates.append(Candidate(choice, profile, attachments))
        available = [option.choice for option in candidates]
        if any(choice not in available for choice in required):
            raise AgentError("collaboration_agent_denied", 403)
        candidates.sort(key=lambda c: required.index(c.choice) if c.choice in required else len(required))
        return candidates

    async def _inputs(self, context: TrustedContext, conversation: str, command: PlanningRequest) -> list[str]:
        """校验保留步骤、已有任务结果和附件。返回供规划使用的文件名，不读取原件正文。"""
        names = []
        await self._access.validate_steps(context, conversation, "auto", command.fixed)
        try:
            for source in command.sources:
                await check_source(self._access.tasks, task_owner(context), conversation, source)
            for reference in command.attachment_refs:
                item = await self._access.conversations.attachments.get(context, conversation, reference)
                if item.state not in {"attached", "ready"}:
                    raise AgentError("collaboration_attachment_unavailable", 409)
                names.append(item.filename)
        except ConversationServiceError as error:
            raise AgentError("collaboration_attachment_unavailable", 403) from error
        except TaskDependencyUnavailable as error:
            raise AgentError("collaboration_source_unavailable", 503) from error
        return names

    async def _generate(self, key: PlanningKey, context: TrustedContext, command: PlanningRequest,
                        choices: list[Candidate], files: list[str]) -> PlanningResult:
        """二次授权覆盖模型排队等待。解析或权限失败时不派发任何图内任务。"""
        if not choices:
            return PlanningResult(status="manual", reason="no_candidates")
        # 超出提案可引用的序号范围时，请用户限定参与者，保留完整的候选选择权。
        if len(choices) > PLANNING_CANDIDATE_LIMIT:
            return PlanningResult(status="manual", reason="plan_too_large")
        sent = False

        async def register(call: ExternalCallDispatch) -> None:
            """在网关准入之后、发送之前重核本次登录、候选、资料和会话。"""
            nonlocal sent
            await self._access.authorization.snapshot(key.owner, {
                "identity_ref": task_identity_reference(context), "trace_id": context.trace_id,
            })
            if await self._inputs(context, key.conversation, command) != files:
                raise AgentError("collaboration_attachment_unavailable")
            if await self._candidates(context, command) != choices:
                raise AgentError("agent_version_changed")
            await self._journal.dispatch(key, call)
            sent = True

        try:
            request = build_request(command, choices, files, context.trace_id)
            turn = await self._model.propose(request, command.model_profile, register,
                                       partial(self._journal.record_usage, key))
            result = to_plan(command, choices, turn)
            if result.plan is not None:
                await self._access.validate_steps(context, key.conversation, "auto", result.plan.steps)
            return result
        except CollaborationStepError as error:
            # 同号重传可能发生在目录变更之后。只保存步骤和请求名单中的位置，不缓存名称或绑定。
            participant = command.participants.index(error.agent) + 1 if error.agent in command.participants else None
            return PlanningResult(
                status="manual",
                reason="agent_knowledge_denied" if error.reason == "agent_knowledge_denied" else "agent_changed",
                step_number=error.step_number, participant_number=participant,
            )
        except (AgentError, TaskAuthorizationDenied):
            return PlanningResult(status="manual", reason="agent_changed")
        except (ModelConfigurationConflict, ModelConfigurationInvalid, ModelConfigurationUnavailable):
            return PlanningResult(status="manual", reason="model_changed")
        except ModelInputTooLarge:
            return PlanningResult(status="manual", reason="plan_too_large")
        except (ModelResponseInvalid, ValueError):
            return PlanningResult(status="manual", reason="plan_invalid")
        except (ModelUnavailable, ModelNotDispatched, TimeoutError, TaskDependencyUnavailable, OSError):
            return PlanningResult(status="manual", reason="planning_unknown" if sent else "model_unavailable")
