"""公开消息、历史和重放共同使用任务原轮次的当前来源授权。"""

from dataclasses import replace

from app.application.conversation.contracts import StoredMessage
from app.application.conversation.errors import ConversationServiceError, translate_task_errors
from app.application.conversation.finalization import PUBLIC_ANSWER_BLOCKED_TEXT
from app.application.tasks.errors import TaskAuthorizationDenied, TaskDependencyUnavailable
from app.application.tasks.inputs import can_amend
from app.application.tasks.models import TaskOwner, TaskState
from app.application.tasks.reasons import public_task_reason
from app.application.tasks.service import TaskService
from app.policies.markdown_output import markdown_literal
from app.policies.task_output import stage_report_text
from app.schemas.conversation import (
    ConversationMessageDisplay,
    ConversationTaskControl,
    ConversationTaskTarget,
    MessageFinishReason,
)
from app.schemas.limits import PUBLIC_ANSWER_TEXT_MAX_CHARS
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.response import ErrorCode


class TaskMessageProjectionAccess:
    """任务链接只定位内容，不能替代本次读取的 owner、原会话和来源核验。"""

    def __init__(self, tasks: TaskService | None) -> None:
        """保存唯一任务应用服务；没有任务能力时只允许普通消息。"""
        self._tasks = tasks

    async def control(self, owner: TaskOwner, conversation_id: str) -> ConversationTaskControl:
        """控制版本不携带来源权限；目标和追问逐项按本次权限投影。"""
        if self._tasks is None:
            return ConversationTaskControl()
        foreground = await self._tasks.foreground(owner, conversation_id)
        projection = ConversationTaskControl(version=foreground.version)
        candidates = foreground.unresolved or (() if foreground.current is None else (foreground.current,))
        for candidate in candidates:
            try:
                run = await self._tasks.get(owner, candidate.task_ref)
            except (TaskAuthorizationDenied, TaskDependencyUnavailable):
                projection.unavailable = True
                continue
            target = ConversationTaskTarget(
                task_ref=run.task_ref, goal=run.goal, state=run.state.value, round_number=run.round.number,
                revision=run.revision, reason_code=public_task_reason(run.reason),
                question=run.question, question_step_ref=run.question_step_ref,
                question_options=list(run.question_options),
                mcp=ConversationMessageMcp.model_validate({"plugin_ids": list(run.plugin_ids)}),
                actions=(["stop"] if foreground.unresolved and run.state is TaskState.WAITING_INPUT
                         else ["stop", "answer"] if run.state is TaskState.WAITING_INPUT and run.question is not None
                         else ["stop", "retry"]
                         if run.state is TaskState.WAITING_INPUT else ["stop"]
                         if run.state in {TaskState.QUEUED, TaskState.RUNNING} else ["again"]),
            )
            if not foreground.unresolved and can_amend(run):
                target.actions.append("amend")
            if foreground.unresolved:
                projection.unresolved_tasks.append(target)
            else:
                projection.current_task = target
        return projection

    async def authorize(self, owner: TaskOwner, conversation_id: str,
                        display: ConversationMessageDisplay) -> None:
        """在交付持久正文前核原轮权限，撤销任务即使已擦除来源也不可重放旧副本。"""
        bindings = {(card.task_ref, card.task_round_number) for card in display.cards
                    if card.task_ref is not None and card.task_round_number is not None}
        for task_ref, number in bindings:
            await self._authorize_round(owner, conversation_id, task_ref, number)

    async def read_message(self, owner: TaskOwner, conversation_id: str, message: StoredMessage) -> StoredMessage:
        """从原轮正式结果或状态投影历史消息，数据库不复制任务正文。"""
        bindings = {(card.task_ref, card.task_round_number) for card in message.display.cards
                    if card.task_ref is not None and card.task_round_number is not None}
        if not bindings:
            return message
        if self._tasks is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        with translate_task_errors():
            for task_ref, number in bindings:
                read = await self._tasks.read_round(owner, task_ref, number)
                current, snapshot = read.current, read.snapshot
                if current.conversation_id != conversation_id or current.state is TaskState.REVOKED:
                    raise TaskAuthorizationDenied("task_projection_unavailable")
                if len(bindings) != 1:
                    continue
                if snapshot.state is TaskState.COMPLETED and snapshot.result is not None:
                    message = replace(message, content_text=snapshot.result.text, content_hash=None,
                                      finish_reason=MessageFinishReason.COMPLETED,
                                      citation_count=len(snapshot.result.citations))
                elif (snapshot.state in {TaskState.WAITING_INPUT, TaskState.FAILED}
                      and not snapshot.question and snapshot.result and snapshot.result.partial_reason):
                    message = replace(message, content_text="本轮核验未完成，已核内容和缺项见任务卡。",
                                      content_hash=None, citation_count=0)
                elif snapshot.state is TaskState.WAITING_INPUT and snapshot.question:
                    text = snapshot.question
                    if snapshot.result is not None:
                        try:
                            report = stage_report_text(snapshot.result, snapshot.question, snapshot.question_options)
                        except ValueError:
                            return replace(message, content_text=PUBLIC_ANSWER_BLOCKED_TEXT, content_hash=None,
                                           finish_reason=MessageFinishReason.CONTENT_FILTERED, citation_count=0)
                        question = markdown_literal(snapshot.question)
                        if len(report) + 2 + len(question) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
                            report = "本轮阶段报告、来源及限制请见任务卡。"
                        text = f"{report}\n\n{question}"
                    message = replace(message, content_text=text, content_hash=None,
                                      citation_count=len(snapshot.result.citations) if snapshot.result else 0)
                elif snapshot.state is TaskState.WAITING_INPUT:
                    text = ("已收到补充，原任务进入下一轮。" if snapshot.reason == "round_amended"
                            else "本轮任务已暂停，请在任务卡查看原因和可用操作。")
                    message = replace(message, content_text=text,
                                      content_hash=None, citation_count=0)
                elif snapshot.state is TaskState.CANCELLED:
                    text = "已被后续问题取代。" if snapshot.reason == "task_superseded" else "任务已结束。"
                    if snapshot.question:
                        question = "当时的追问（未回答）：" + markdown_literal(snapshot.question)
                        report = ""
                        if snapshot.result is not None:
                            try:
                                report = stage_report_text(
                                    snapshot.result, snapshot.question, snapshot.question_options)
                            except ValueError:
                                return replace(message, content_text=PUBLIC_ANSWER_BLOCKED_TEXT, content_hash=None,
                                               finish_reason=MessageFinishReason.CONTENT_FILTERED, citation_count=0)
                        if len(text) + len(report) + len(question) + 4 > PUBLIC_ANSWER_TEXT_MAX_CHARS:
                            report = "当时的阶段报告、来源及限制请见任务卡。"
                        text = "\n\n".join(part for part in (text, report, question) if part)
                    message = replace(message, content_text=text, content_hash=None,
                                      finish_reason=MessageFinishReason.CANCELLED,
                                      citation_count=len(snapshot.result.citations) if snapshot.result else 0)
                elif snapshot.state is TaskState.FAILED:
                    message = replace(message, content_text="任务未完成，请查看任务状态。", content_hash=None,
                                      finish_reason=MessageFinishReason.ERROR)
        return message

    async def _authorize_round(self, owner: TaskOwner, conversation_id: str, task_ref: str, number: int) -> None:
        """拒绝越会话链接、已撤销任务及当前不再获准的来源。"""
        if self._tasks is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        with translate_task_errors():
            run = await self._tasks.authorize_round(owner, task_ref, number)
            if run.conversation_id != conversation_id:
                raise TaskAuthorizationDenied("task_origin_conversation_mismatch")
            if run.state is TaskState.REVOKED:
                raise TaskAuthorizationDenied("task_projection_revoked")
